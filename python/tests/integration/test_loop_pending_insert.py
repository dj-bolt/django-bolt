"""A scalar QuerySet can still be a native plan when an INSERT begins."""

from __future__ import annotations

import threading

import pytest
from django.db import connections, models
from django.db.models.functions import Cast, Coalesce
from django.test import override_settings

from django_bolt import BoltAPI, _orm_native, async_orm
from django_bolt._orm_eligibility import can_compile

from ..test_orm_resolved_insert_operands import Source, Target, insert
from . import test_async_orm_on_loop_postgres as pg
from .test_loop_interception import trace_compilation
from .test_loop_native import check, django_calls

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_scalar_subquery_is_only_resolved_when_the_write_is_ready(on_loop):
    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Source)
        editor.create_model(Target)
    Source.objects.using(pg.ALIAS).bulk_create([Source(number=3), Source(number=2)])
    api = BoltAPI()

    @api.get("/read")
    async def read():
        targets = Target.objects.using(pg.ALIAS)
        for wrap in (lambda q: q, lambda q: Cast(q, models.IntegerField()), lambda q: Coalesce(q, 9)):
            source = Source.objects.using(pg.ALIAS).filter(number__gt=1).order_by("number").values("number")[:1]
            stored = source._query
            assert type(stored) is _orm_native._Pending
            operand = wrap(source)
            compiler = insert(connections[pg.ALIAS], [{"number": operand}])
            assert can_compile(compiler)
            assert source._query is stored and source._result_cache is None
            with trace_compilation() as events, django_calls() as calls:
                obj = await targets.acreate(number=operand)
            assert not calls["SQLInsertCompiler.as_sql"]
            assert [owner for name, owner in events if name == "SQLInsertCompiler"] == [threading.get_ident()]
            assert source._result_cache is None
            assert obj.following == 3
            assert (await targets.aget(pk=obj.pk)).number == 2
        return {"ok": True}

    try:
        with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True):
            check(api)
    finally:
        async_orm.configure()
