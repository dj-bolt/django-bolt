"""
Pre-compiled primary-key user loading.

Django recompiles the SELECT statement for every ``Model.objects.get(pk=...)``
call — as_sql/pre_sql_setup/add_q run per query. Profiled under load, that
compilation is roughly two thirds of the per-request cost of loading
``request.user``, and it happens on every authenticated request that touches
the user. Following the framework's do-it-once-at-registration principle, the
default user loaders compile the pk SELECT once per (model, database alias)
and execute it directly, materializing the instance with ``Model.from_db``
exactly as a QuerySet row would be. The row goes through the same database
converters as a QuerySet row, so a UUID primary key on SQLite is a ``UUID``.

The fast path only applies when the model's default manager uses the stock
``get_queryset``. A manager that overrides it may inject dynamic WHERE
clauses (time windows, tenancy, feature flags), which a one-time compile
would freeze; those models transparently fall back to a per-call
``manager.get(pk=...)`` — the exact behavior this module replaces.

This module is a leaf (imported by both ``backends`` and ``user_loader``) so
it must not import from either.
"""

from __future__ import annotations

from typing import Any

from django.core.exceptions import SynchronousOnlyOperation, ValidationError
from django.db import DEFAULT_DB_ALIAS, connections, models, router

from .. import _orm_resolved, async_orm
from ..concurrency import run_in_orm_executor

# (column position, converters, expression) for each column that the database
# converts, as SQLCompiler.get_converters gives them.
_Converters = tuple[tuple[int, list[Any], Any], ...]

# (model, db_alias) -> (select-by-pk SQL, concrete field attnames, converters),
# or None when the model's manager customizes queryset construction and the
# loader must fall back to the ORM per call.
_pk_query_cache: dict[tuple[type, str], tuple[str, list[str], _Converters] | None] = {}


def _compiled_pk_query(model: type, alias: str) -> tuple[str, list[str], _Converters] | None:
    key = (model, alias)
    if key in _pk_query_cache:
        return _pk_query_cache[key]

    manager = model._default_manager
    if type(manager).get_queryset is not models.Manager.get_queryset:
        # Overridden get_queryset (directly or via a manager subclass) can
        # filter dynamically — never freeze it into a compiled statement.
        compiled = None
    else:
        # Same SELECT column order as a QuerySet row (concrete fields in
        # Meta order — what from_db expects), single %s param for the pk.
        query = manager.using(alias).filter(pk=1).query
        compiler = query.get_compiler(alias)
        sql, _params = _orm_resolved.render(compiler)
        fields = [f.attname for f in model._meta.concrete_fields]
        # The converters that a QuerySet applies to each row, such as str to
        # UUID on SQLite. Find them once, with the SELECT.
        converters = tuple(
            (position, column_converters, expression)
            for position, (column_converters, expression) in compiler.get_converters(
                [column for column, _sql, _alias in compiler.select]
            ).items()
        )
        compiled = (sql, fields, converters)

    _pk_query_cache[key] = compiled
    return compiled


def load_user_by_pk_sync(model: type, user_id: Any) -> Any | None:
    """
    Load a user by primary key, skipping per-call SQL compilation when safe.

    Behaviorally equivalent to ``model._default_manager.get(pk=user_id)``
    returning ``None`` for a missing or malformed pk, and for a pk that is
    too large for the database. Models whose default
    manager customizes ``get_queryset`` use that manager per call instead of
    the compiled statement.

    A user with ``is_active=False`` is no user: the result is ``None``, as
    Django's ``ModelBackend.get_user`` gives for a user that cannot
    authenticate. The check reads the loaded row. It adds no query.
    """
    pk_field = model._meta.pk
    try:
        pk_python = pk_field.to_python(user_id)
    except ValidationError:
        # Garbage/stale token subject — same outcome as DoesNotExist.
        return None

    alias = router.db_for_read(model) or DEFAULT_DB_ALIAS
    compiled = _compiled_pk_query(model, alias)
    if compiled is None:
        try:
            user = model._default_manager.using(alias).get(pk=pk_python)
        except model.DoesNotExist:
            return None
        return user if getattr(user, "is_active", True) else None

    connection = connections[alias]
    try:
        pk_value = pk_field.get_db_prep_value(pk_python, connection)
    except (ValueError, TypeError):
        return None

    sql, fields, converters = compiled
    with connection.cursor() as cursor:
        try:
            cursor.execute(sql, (pk_value,))
        except OverflowError:
            # The database driver cannot bind an integer of this size, as
            # sqlite3 cannot above 64 bits. No row has this pk.
            return None
        row = cursor.fetchone()
    return _user_from_row(model, alias, fields, converters, row, connection)


async def load_user_by_pk(model: type, user_id: Any) -> Any | None:
    """
    Load a user by primary key from async code: ``load_user_by_pk_sync`` with the query awaited.

    With ``BOLT_ASYNC_ORM_ON_LOOP``, the compiled statement runs on the event
    loop. Each other load runs ``load_user_by_pk_sync`` on the ORM pool: the
    setting is off, the manager of the model builds its own QuerySet, or the
    read needs the connection of Django.
    """
    if async_orm.enabled and model not in async_orm._models_on_threads:
        pk_field = model._meta.pk
        try:
            pk_python = pk_field.to_python(user_id)
        except ValidationError:
            return None
        alias = router.db_for_read(model) or DEFAULT_DB_ALIAS
        compiled = _compiled_pk_query(model, alias)
        if compiled is not None:
            connection = connections[alias]
            try:
                pk_value = pk_field.get_db_prep_value(pk_python, connection)
            except (ValueError, TypeError):
                return None
            sql, fields, converters = compiled
            rows = await async_orm.fetch(alias, sql, (pk_value,))
            if rows is not None:
                try:
                    return _user_from_row(model, alias, fields, converters, rows[0] if rows else None, connection)
                except SynchronousOnlyOperation:
                    # The code that builds the user queried. Only a thread can run it: see ``async_orm._fetch_all``.
                    async_orm._models_on_threads.add(model)
    return await run_in_orm_executor(load_user_by_pk_sync, model, user_id)


def _user_from_row(
    model: type, alias: str, fields: list[str], converters: _Converters, row: Any, connection: Any
) -> Any | None:
    """Build the user from the row of the compiled statement, as a QuerySet builds an instance."""
    if row is None:
        return None
    if converters:
        row = list(row)
        for position, column_converters, expression in converters:
            value = row[position]
            for converter in column_converters:
                value = converter(value, expression, connection)
            row[position] = value
    user = model.from_db(alias, fields, row)
    # As ModelBackend.user_can_authenticate: a model with no is_active field is active.
    return user if getattr(user, "is_active", True) else None
