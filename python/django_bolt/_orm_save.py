"""PostgreSQL saves for ordinary single-table models without save hooks."""

from __future__ import annotations

from datetime import date, datetime
from functools import lru_cache
from types import BuiltinFunctionType, FunctionType
from typing import Any
from uuid import uuid4

import django
from asgiref.sync import sync_to_async
from django.core.exceptions import EmptyResultSet, SynchronousOnlyOperation
from django.db import DatabaseError, connections
from django.db.models import F, Field, ForeignKey, JSONField, Manager, Model, OneToOneField, QuerySet, Value
from django.db.models.base import ModelBase
from django.db.models.expressions import BaseExpression, Col, DatabaseDefault
from django.db.models.fields import NOT_PROVIDED, return_None
from django.db.models.signals import post_init, post_save, pre_init, pre_save
from django.db.models.sql import InsertQuery, UpdateQuery
from django.utils.functional import cached_property
from django.utils.timezone import now

from . import (
    _core,
    _orm_direct,
    _orm_hooks,
    _orm_native_writes,
    _orm_resolved,
    _orm_schema,
    _orm_transaction,
    _orm_transforms,
    _orm_writes,
    async_orm,
)
from ._orm_construction import filter_for_read
from ._orm_eligibility import _NODES, can_compile, safe_value
from ._orm_queryset import has_routers, standard_manager, standard_queryset

_asave = Model.asave
_POSITIONAL_SAVE = django.VERSION[:2] == (5, 2) and _asave is _orm_hooks.original(Model, "asave")
_acreate = QuerySet.acreate
_create = _orm_hooks.original(QuerySet, "create")
_init = _orm_hooks.original(Model, "__init__")
# Both classes can be constructed by Field.get_default(). Their inherited
# deconstructible constructors need the same checks as other expressions.
_DB_DEFAULT_HOOKS = (_orm_transforms._guard(DatabaseDefault), _orm_transforms._GUARDS[Value])
_COLUMN_CONVERTERS = _core._OrmGuard(tuple(_orm_hooks.django_hooks((Col,), ("get_db_converters",)).values()))
_SAVE_HOOKS = {
    name: _orm_hooks.original(Model, name)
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


def _insert_expression(value: Any) -> bool:
    # Only identify candidates here. The complete INSERT walk validates
    # nested operands, hooks and locks before any expression is resolved.
    cls = type(value)
    return cls is QuerySet or (type(cls) is type and cls in _NODES and issubclass(cls, (BaseExpression, F)))


def _safe_default(value: Any, *, allow_expression: bool = False) -> bool:
    """Only known non-querying factories can run on the loop."""
    if not callable(value):
        return _plain_value(value) or (allow_expression and _insert_expression(value))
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


@lru_cache
def _db_default_guard(cls):
    checks = list(_orm_hooks.django_hooks((cls,), ("get_default", "has_default", "has_db_default")).values())
    expected = {"db_returning": _orm_hooks.original(Field, "db_returning", property)}
    for name in ("_get_default", "_db_default_expression"):
        descriptor = vars(Field).get(name)
        if type(descriptor) is not cached_property or not _orm_hooks.stock(name, descriptor.func):
            return None
        expected[name] = descriptor
        checks.append(_orm_hooks.constants(vars(descriptor), func=descriptor.func))
    for base in cls.__mro__:
        if base is Field:
            checks.append(_orm_hooks.constants(vars(base), **expected))
            break
        checks.append(_orm_hooks.constants(vars(base), expected))
    return _core._OrmGuard(tuple(checks))


def _ordinary_db_default(field: Field) -> bool:
    """Check the factory Django may cache before Model.__init__ calls it."""
    data = vars(field)
    if (
        field.primary_key
        or any(guard is None or not guard.unchanged() for guard in _DB_DEFAULT_HOOKS)
        or "db_returning" in data
        or not _orm_hooks.check_cached(_db_default_guard, type(field))
        or not safe_value(data["db_default"], sql_only=True)
        or not safe_value(data.get("_db_default_expression"), sql_only=True)
    ):
        return False
    return _ordinary_cached_default(field)


def _ordinary_cached_default(field: Field) -> bool:
    """A field can cache its factory even when a previous insert supplied every value."""
    data = vars(field)
    if "_get_default" not in data:
        return True
    cached = data["_get_default"]
    if cached is return_None or cached is str:
        return True
    if cached is data.get("default") and callable(cached):
        return (type(field) is JSONField and (cached is dict or cached is list)) or _safe_default(cached)
    # A literal Python default and a database default both cache a closure.
    codes = vars(Field)["_get_default"].func.__code__.co_consts
    return type(cached) is FunctionType and any(cached.__code__ is code for code in codes)


def _safe_relation(field: ForeignKey, value: Any) -> bool:
    """Assignment reads the target field. A deferred target needs a synchronous query."""
    if value is None:
        return True
    model = type(value)
    if (
        model is not field.remote_field.model
        or has_routers()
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
    _orm_hooks.configure_method(Model, "asave", _asave, asave, enabled=enabled)
    _orm_hooks.configure_method(QuerySet, "acreate", _acreate, acreate, enabled=enabled)


@lru_cache(maxsize=1)
def _save_query_hooks():
    """Cache the live class checks for Model._do_update() and Model._do_insert()."""
    if not _orm_direct._manager_proxies(Manager, "using", "_insert"):
        return None
    manager = _orm_hooks.class_hooks(Manager, ("get_queryset",), using=Manager.using, _insert=Manager._insert)
    if manager is None:
        return None
    methods = {name: _orm_hooks.original(QuerySet, name) for name in ("using", "filter", "_update", "_insert")}
    return _core._OrmGuard((*manager, _orm_hooks.constants(QuerySet, **methods)))


def _save_queries(model: type[Model]) -> bool:
    return _orm_hooks.check_cached(_save_query_hooks) and standard_manager(model._base_manager)


def _ordinary(model: type[Model], *, create_values: dict | None = None, resolve_defaults=False) -> bool:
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
    # Upserts resolve callable defaults before constructing the model.
    # create() passes the supplied values through unchanged.
    accepts = _safe_default if resolve_defaults else _plain_value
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
        elif cls is JSONField:
            if not _orm_writes._plain_json(field):
                return False
            if (
                create_values is not None
                and field.attname not in create_values
                and (not _orm_hooks.check_cached(_db_default_guard, cls) or not _ordinary_cached_default(field))
            ):
                return False
        elif cls.__module__ != "django.db.models.fields":
            return False
        if type(attrs.get(field.attname)) is not cls.descriptor_class or not safe_value(field, sql_only=True):
            return False
        if vars(field).get("db_default", NOT_PROVIDED) is not NOT_PROVIDED and not _ordinary_db_default(field):
            return False
        if create_values is not None and field.attname in create_values:
            value = create_values[field.attname]
            if not accepts(value) and (resolve_defaults or not _insert_expression(value)):
                return False
        if (
            create_values is not None
            and field.name not in create_values
            and field.attname not in create_values
            and field.has_default()
            and not (cls is JSONField and (field.default is dict or field.default is list))
            and not _safe_default(field.default, allow_expression=not resolve_defaults)
        ):
            return False
    opts = model._meta
    return (
        not opts.proxy
        and not opts.abstract
        and not opts.parents
        and not opts.select_on_save
        and not opts.private_fields
        and _save_queries(model)
        and model.__getattribute__ is object.__getattribute__
        and model.__setattr__ is object.__setattr__
        and all(getattr(model, name) is original for name, original in _SAVE_HOOKS.items())
        and not pre_save.has_listeners(model)
        and not post_save.has_listeners(model)
    )


def _ordinary_returning(model, fields) -> bool:
    """Check every column before a write needs its converters on the loop."""
    if not _COLUMN_CONVERTERS.unchanged() or not _orm_native_writes._RETURNING.unchanged():
        return False
    for field in fields:
        cls = type(field)
        guard = _orm_schema._FILTER_CHECKS.get(cls)
        if guard is None or not guard.unchanged() or not _orm_schema._ordinary(field, cls, model._meta.db_table, model):
            return False
    return True


def _compile_resolved_insert(compiler, obj: Model, *, in_transaction: bool):
    """Check every operand before pre_save or expression resolution can run."""
    if not can_compile(compiler, leased=in_transaction) or not _orm_native_writes.resolved_supported(compiler):
        return None
    if django.VERSION >= (6, 0):
        # Match Model._save_table()'s first pre_save pass. An automatic
        # timestamp can replace a supplied expression before RETURNING.
        for field in compiler.query.fields:
            value = field.pre_save(obj, add=True)
            if hasattr(value, "resolve_expression") and field not in compiler.returning_fields:
                compiler.returning_fields.append(field)
    if not _ordinary_returning(type(obj), compiler.returning_fields):
        return None
    # A decline must leave application hooks to Django on its own thread.
    return _orm_resolved.compile_statement(compiler, checked=True, in_transaction=in_transaction)


async def _insert(obj: Model, fields: list, pool: Any, wrapper: Any = None, *, resolved: bool = False) -> bool:
    """Insert once. False means the pool never sent a statement."""
    if wrapper is None:
        # An upsert or a zero-row UPDATE can run hooks before the INSERT.
        if not _save_queries(type(obj)):
            return False
        wrapper = connections[pool.alias]
    compiler = None
    try:
        if resolved and (not _orm_resolved.enabled() or not _orm_native_writes._INSERT.unchanged()):
            return False
        statement = None if resolved else _orm_native_writes.compile_insert(type(obj), fields, [obj], wrapper, {})
        if statement is None:
            in_transaction = isinstance(pool, _orm_transaction._TransactionPool)
            query = InsertQuery(type(obj))
            query.insert_values(fields, [obj])
            compiler = query.get_compiler(using=pool.alias)
            compiler.returning_fields = list(obj._meta.db_returning_fields)
            if resolved:
                statements = _compile_resolved_insert(compiler, obj, in_transaction=in_transaction)
                if statements is None:
                    return False
            else:
                statements = _orm_resolved.render(compiler, in_transaction=in_transaction)
            (statement,) = statements
    except SynchronousOnlyOperation:
        if _orm_writes._owns_adapters(wrapper):
            raise
        return False
    rows = await pool.insert(wrapper, *statement)
    if rows is None:
        _orm_writes._check_prepared_retry(wrapper)
        return False
    if rows and compiler is not None and len(compiler.returning_fields) > 1:
        rows = _orm_native_writes.returning_rows(type(obj), wrapper, rows, compiler)
        values = next(iter(rows))
        if django.VERSION >= (6, 0):
            obj._assign_returned_values(values, compiler.returning_fields)
        else:
            for field, value in zip(compiler.returning_fields, values, strict=False):
                setattr(obj, field.attname, value)
    elif rows:
        converted = _orm_native_writes.returning_rows(type(obj), wrapper, rows, compiler)
        obj.pk = next(iter(converted))[0]
    return True


def _default_layout(opts, returning) -> bool:
    """PostgreSQL returns keys and database defaults in concrete field order."""
    expected = [
        field
        for field in opts.concrete_fields
        if field is opts.pk or vars(field).get("db_default", NOT_PROVIDED) is not NOT_PROVIDED
    ]
    return len(expected) == len(returning) and all(
        field is actual for field, actual in zip(expected, returning, strict=True)
    )


def _insert_returning(model) -> list | None:
    """Validate the key or complete set of server defaults before preparing an insert."""
    opts = model._meta
    returning = opts.db_returning_fields
    if type(returning) is not list or not returning:
        return None
    if len(returning) == 1:
        return returning if returning[0] is opts.pk else None
    if (
        not _orm_resolved.enabled()
        or not _orm_native_writes._INSERT.unchanged()
        or not _default_layout(opts, returning)
        or not _ordinary_returning(model, returning)
        or any(not _ordinary_db_default(field) for field in returning if field is not opts.pk)
    ):
        return None
    return returning


def _save_plan(obj: Model, qs: QuerySet, force_insert: bool, force_update: bool, update_fields: Any):
    """Read concrete fields and determine how Django will save the current primary key."""
    opts = obj._meta
    returning = opts.db_returning_fields
    if type(returning) is not list:
        return None
    db_defaults = len(returning) > 1
    if db_defaults and not _default_layout(opts, returning):
        return None
    fields = _orm_writes._insert_fields(qs, [obj], allow_db_defaults=db_defaults)
    if not fields or any(name in vars(obj) for name in _SAVE_HOOKS):
        return None
    inserting = force_insert or obj.pk is None
    # An explicit override still belongs in the database's RETURNING list.
    resolved_insert = db_defaults
    for field in fields:
        value = getattr(obj, field.attname)
        if not _plain_value(value):
            if not inserting or not _insert_expression(value):
                return None
            resolved_insert = True
    if update_fields is not None:
        if type(update_fields) not in (list, tuple, set, frozenset) or not update_fields:
            return None
        update_fields = frozenset(update_fields)
        if not update_fields.issubset(obj._meta._non_pk_concrete_field_names):
            return None
    if (force_update or update_fields) and (force_insert or obj.pk is None):
        return None
    return fields, inserting, resolved_insert, update_fields


async def _save(
    obj: Model, qs: QuerySet, force_insert: bool, force_update: bool, update_fields: Any
) -> tuple[bool, str | None]:
    """Return the selected alias for a safe retry before any write has run."""
    plan = _save_plan(obj, qs, force_insert, force_update, update_fields)
    if plan is None:
        return False, None
    obj._prepare_related_fields_for_save(operation_name="save")
    db, recheck, alias = await _orm_writes._insert_writer(qs)
    if db is None:
        return False, alias
    pool, wrapper = db
    if recheck:
        # The router receives the instance and may even assign its primary key.
        plan = _save_plan(obj, qs, force_insert, force_update, update_fields) if _ordinary(type(obj)) else None
        if plan is None:
            return False, alias
    fields, inserting, resolved_insert, update_fields = plan
    if inserting:
        if not await _insert(obj, fields, pool, wrapper, resolved=resolved_insert):
            return False, alias
    else:
        values = [
            (f, None, f.pre_save(obj, False))
            for f in fields
            if not f.primary_key and (not update_fields or f.name in update_fields or f.attname in update_fields)
        ]
        if not values:
            return False, alias
        base = type(obj)._base_manager.using(pool.alias)
        try:
            statement = _orm_native_writes.compile_update(
                base, wrapper, {f.attname: value for f, _, value in values}, filters={"pk": obj.pk}
            )
            if statement is None:
                query = filter_for_read(base, pk=obj.pk).query.chain(UpdateQuery)
                query.add_update_fields(values)
                statement = _orm_resolved.render(query.get_compiler(using=pool.alias))
            sql, params = statement
        except EmptyResultSet:
            count = 0
        except SynchronousOnlyOperation:
            if _orm_writes._owns_adapters(wrapper):
                raise
            return False, alias
        else:
            count = await pool.command(wrapper, sql, params) if sql else 0
            if count is None:
                _orm_writes._check_prepared_retry(wrapper)
                return False, alias
        if count == 0:
            # Django 5.2 raises DatabaseError, 6.0+ a per-model subclass.
            error = getattr(type(obj), "NotUpdated", DatabaseError)
            if force_update:
                raise error("Forced update did not affect any rows.")
            if update_fields:
                raise error("Save with update_fields did not affect any rows.")
            # A confirmed zero-row UPDATE is the one case where save()
            # proceeds to INSERT. Never reissue that UPDATE.
            if not await _insert(obj, fields, pool, resolved=resolved_insert):
                await _orm_transaction.fallback(_asave, obj, force_insert=True, using=pool.alias)
                return True, None
    obj._state.db = pool.alias
    obj._state.adding = False
    return True, None


async def asave(
    self: Model,
    *args: Any,
    force_insert: bool = False,
    force_update: bool = False,
    using: str | None = None,
    update_fields: Any = None,
) -> None:
    if args and _POSITIONAL_SAVE:
        # Django 5.2 reports this deprecation three frames up. Invoke the
        # original parser at the public boundary so it names the caller and
        # retains Django's duplicate argument and arity errors.
        force_insert, force_update, using, update_fields = self._parse_save_params(
            *args,
            method_name="asave",
            force_insert=force_insert,
            force_update=force_update,
            using=using,
            update_fields=update_fields,
        )
        args = ()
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
        saved, alias = await _save(self, qs, force_insert, force_update, update_fields)
        if saved:
            return
        if alias is not None:
            using = alias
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
    saved, alias = await _save(obj, self, True, False, None)
    if not saved:
        # Do not repeat the constructor, defaults or a completed routing decision.
        _orm_transaction.allow_fallback()
        await sync_to_async(lambda: obj.save(force_insert=True, using=self.db if alias is None else alias))()
    if hasattr(self, "_fetch_mode"):
        obj._state.fetch_mode = self._fetch_mode
    return obj


acreate.alters_data = True
