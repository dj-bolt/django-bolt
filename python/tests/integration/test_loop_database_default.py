"""A resolved database default in UPDATE must use the table's own default."""

from __future__ import annotations

import pytest
from django.db import connections
from django.db.models import Value
from django.db.models.expressions import DatabaseDefault
from django.test import override_settings

from django_bolt import BoltAPI, _orm_resolved, async_orm
from tests.test_orm_resolved_writes import Record

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_update_uses_column_default(on_loop, monkeypatch):
    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Record)
    rows = Record.objects.using(pg.ALIAS)
    rows.create(code="a", count=1)
    rows.create(code="b", count=2)
    statements = []
    compile_statement = _orm_resolved.compile_statement

    def record(compiler, **kwargs):
        statement = compile_statement(compiler, **kwargs)
        if statement and isinstance(statement, tuple) and statement[0].startswith("UPDATE"):
            statements.append(statement)
        return statement

    monkeypatch.setattr(_orm_resolved, "compile_statement", record)
    api = BoltAPI()

    @api.get("/read")
    async def read():
        assert await rows.filter(code="a").aupdate(count=DatabaseDefault(Value(99))) == 1
        result = rows.order_by("code").values_list("count", flat=True)
        assert [n async for n in result] == [5, 2]
        assert len(statements) == 1 and " = DEFAULT" in statements[0][0]
        return {"ok": True}

    try:
        with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True):
            check(api)
    finally:
        async_orm.configure()
