"""Exercise real PostgreSQL in_bulk() batching and projection semantics."""

from __future__ import annotations

import django
import pytest
from django.db import connections, models

from django_bolt import BoltAPI
from django_bolt.testing import TestClient
from tests.test_models import Tag

from . import test_async_orm_on_loop_postgres as pg

on_loop = pg.on_loop
loop_selects = pg.loop_selects

pytestmark = pytest.mark.postgres


class BulkEntry(models.Model):
    pk = models.CompositePrimaryKey("tenant", "number")
    tenant = models.IntegerField()
    number = models.IntegerField()
    code = models.CharField(max_length=16)

    class Meta:
        app_label = "django_bolt"
        constraints = [models.UniqueConstraint(fields=["code"], name="bulk_code")]


@pytest.fixture
def entries(on_loop):
    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(BulkEntry)
    qs = BulkEntry.objects.using(pg.ALIAS).order_by("tenant", "number")
    qs.bulk_create([BulkEntry(tenant=i // 2, number=i % 2, code=str(i)) for i in range(5)])
    return qs


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_bulk_batches_preserve_order_and_duplicates(entries, loop_selects, monkeypatch):
    api = BoltAPI()
    ids = [(1, 0), (0, 1), (1, 1), (1, 0), (0, 0), (99, 99), (2, 0)]
    expected = {}
    for offset in range(0, len(ids), 2):
        expected.update(entries.in_bulk(ids[offset : offset + 2]))

    @api.get("/batch")
    async def batch():
        db = connections[pg.ALIAS]
        monkeypatch.setattr(db.features, "max_query_params", 4)
        if django.VERSION[:2] == (6, 0):
            monkeypatch.setattr(db.ops, "bulk_batch_size", lambda _fields, _objs: 2)
        actual = await entries.ain_bulk(ids)
        assert list(actual.items()) == list(expected.items())
        assert len(loop_selects) == 4
        assert await entries.ain_bulk([]) == {}
        assert len(loop_selects) == 4
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/batch").json() == {"ok": True}


def test_bulk_constraint_distinct_and_defer(entries, loop_selects):
    api = BoltAPI()
    by_code = entries.in_bulk(field_name="code")
    by_tenant = entries.distinct("tenant").in_bulk(field_name="tenant")

    @api.get("/keys")
    async def keys():
        assert await entries.ain_bulk(by_code, field_name="code") == by_code
        assert await entries.distinct("tenant").ain_bulk(field_name="tenant") == by_tenant
        assert await entries.only("code").ain_bulk(field_name="code") == by_code
        assert len(loop_selects) == 3
        with pytest.raises(ValueError, match="unique field"):
            await entries.ain_bulk(field_name="tenant")
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/keys").json() == {"ok": True}


@pytest.mark.skipif(django.VERSION < (6, 1), reason="Django 6.1 added projections to in_bulk()")
def test_bulk_projections_follow_django(entries, loop_selects):
    api = BoltAPI()
    ids = [(0, 0), (1, 0), (2, 0)]
    projections = [
        entries.values(),
        entries.values("code"),
        entries.values("pk", "code"),
        entries.values_list("code"),
        entries.values_list("code", "pk"),
        entries.values_list("code", named=True),
        entries.values_list("code", flat=True),
        entries.values_list("pk", flat=True),
        entries.annotate(marker=models.Value(3)).values("code", "marker"),
    ]
    expected = [qs.in_bulk(ids) for qs in projections]
    tags = Tag.objects.using(pg.ALIAS).values_list("description", named=True)
    named = tags.in_bulk(["rust"], field_name="name")

    @api.get("/projections")
    async def projected():
        for qs, wanted in zip(projections, expected, strict=True):
            assert await qs.ain_bulk(ids) == wanted
        actual = await tags.ain_bulk(["rust"], field_name="name")
        assert actual == named
        assert actual["rust"]._fields == named["rust"]._fields
        assert len(loop_selects) == len(projections) + 1
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/projections").json() == {"ok": True}
