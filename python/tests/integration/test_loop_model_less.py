"""Compile Django's expression queries without a model."""

import threading

import pytest
from asgiref.sync import sync_to_async
from django.db import models
from django.db.models.sql import Query
from django.db.models.sql.constants import SINGLE
from django.utils.asyncio import async_unsafe

from django_bolt import BoltAPI
from django_bolt.testing import TestClient

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_interception import trace_compilation

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


def _evaluate():
    condition = models.Q(amount__gte=models.F("minimum"))
    unique = models.Q(enabled=True) & ~models.Exists(pg._posts().filter(title="Loops"))
    scalar = Query(None)
    scalar.set_select([models.Value(7)])
    aggregate = Query(None)
    aggregate.add_annotation(models.Count("*"), "n")
    return (
        condition.check({"amount": 7, "minimum": 5}, using=pg.ALIAS),
        condition.check({"amount": 3, "minimum": 5}, using=pg.ALIAS),
        unique.check({"enabled": True}, using=pg.ALIAS),
        scalar.get_compiler(using=pg.ALIAS).execute_sql(SINGLE)[0],
        aggregate.get_compiler(using=pg.ALIAS).execute_sql(SINGLE)[0],
    )


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_checks_and_expression_queries_compile_on_loop(on_loop):
    expected = _evaluate()
    assert expected == (True, False, False, 7, 1)
    api = BoltAPI()
    hooks = []

    class ApplicationValue(models.Value):
        @async_unsafe
        def as_sql(self, *args, **kwargs):
            hooks.append(threading.get_ident())
            return super().as_sql(*args, **kwargs)

    @api.get("/check")
    async def check():
        owner = threading.get_ident()
        with trace_compilation() as events:
            result = await sync_to_async(_evaluate)()
        assert result == expected
        compiled = [thread for name, thread in events if name == "SQLCompiler"]
        assert len(compiled) >= len(result) and all(thread == owner for thread in compiled), events
        assert await sync_to_async(models.Q(value=3).check)({"value": ApplicationValue(3)}, using=pg.ALIAS)
        assert len(hooks) == 1 and hooks[0] != owner
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/check")
        assert response.status_code == 200, response.text
