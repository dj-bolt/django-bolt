"""Compare array membership against an explicitly routed inner SELECT."""

from __future__ import annotations

from datetime import date

import pytest
from django.contrib.postgres.expressions import ArraySubquery
from django.contrib.postgres.fields import ArrayField, DateRangeField
from django.db import connections, models
from django.db.models import F, OuterRef
from django.test.utils import isolate_apps

from django_bolt import BoltAPI
from django_bolt._orm_resolved import compile_statement

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check, django_calls

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_array_in_explicitly_routed_query(on_loop):
    with isolate_apps():

        class Record(models.Model):
            tags = ArrayField(models.IntegerField())
            active = models.BooleanField()

            class Meta:
                app_label = "array_in"

        db = connections[pg.ALIAS]
        with db.schema_editor() as editor:
            editor.create_model(Record)
        records = Record.objects.using(pg.ALIAS)
        first = records.create(tags=[1, 2], active=True)
        records.create(tags=[2, 1], active=False)
        last = records.create(tags=[1, 2], active=False)

        def query(alias):
            tags = Record.objects.using(alias).filter(active=True).values("tags")
            return records.filter(tags__in=tags).order_by("pk").values_list("pk", flat=True)

        statement = query(pg.ALIAS).query.get_compiler(pg.ALIAS).as_sql()
        with db.cursor() as cursor:
            cursor.execute(*statement)
            expected = [pk for (pk,) in cursor.fetchall()]
        assert expected == [first.pk, last.pk]
        api = BoltAPI()

        @api.get("/read")
        async def read():
            assert compile_statement(query(pg.ALIAS).query.get_compiler(pg.ALIAS)) == statement
            with django_calls() as calls:
                assert [pk async for pk in query(pg.ALIAS)] == expected
                with pytest.raises(ValueError, match="different databases"):
                    await query("another_alias").aexists()
            assert not calls["SQLCompiler.as_sql"]
            return {"ok": True}

        check(api)


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_order_by_annotated_array_elements(on_loop):
    with isolate_apps():

        class Event(models.Model):
            dates = DateRangeField()
            details = ArrayField(models.JSONField())

            class Meta:
                app_label = "array_order"

        db = connections[pg.ALIAS]
        with db.schema_editor() as editor:
            editor.create_model(Event)
        events = Event.objects.using(pg.ALIAS)

        def create(year, name):
            return events.create(dates=(date(year, 1, 1), date(year, 3, 1)), details=[{"name": name}])

        older = create(2020, "Ada")
        second = create(2024, "Zed")
        first = create(2024, "Ada")

        def query():
            starts = events.filter(pk=OuterRef("pk")).values("dates__startswith")
            return (
                events.annotate(starts=ArraySubquery(starts), ending=F("dates__endswith"), detail=F("details__0"))
                .values_list("pk", "starts", "ending", "detail")
                .order_by(F("starts__0__year").desc(nulls_last=True), "ending__month", F("detail__name"))
            )

        statement = query().query.get_compiler(pg.ALIAS).as_sql()
        with db.cursor() as cursor:
            cursor.execute(*statement)
            expected = [row[0] for row in cursor.fetchall()]
        assert expected == [first.pk, second.pk, older.pk]
        api = BoltAPI()

        @api.get("/read")
        async def read():
            assert compile_statement(query().query.get_compiler(pg.ALIAS)) == statement
            with django_calls() as calls:
                assert [row[0] async for row in query()] == expected
            assert not calls["SQLCompiler.as_sql"]
            return {"ok": True}

        check(api)
