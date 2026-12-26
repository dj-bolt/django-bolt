"""Keep application field code on Django's thread during PostgreSQL compilation."""

from __future__ import annotations

import threading

import pytest
from asgiref.sync import sync_to_async
from django.contrib.postgres.fields import ArrayField, HStoreField
from django.contrib.postgres.search import SearchQueryField, SearchVectorField
from django.db import connections, models
from django.test.utils import isolate_apps

from django_bolt import BoltAPI
from django_bolt.testing import TestClient
from tests.test_models import Author

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_interception import trace_compilation

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_django_compiles_array_columns_on_the_caller_loop(on_loop):
    api = BoltAPI()

    with isolate_apps():

        class Matrix(models.Model):
            values = ArrayField(models.IntegerField(), size=4)
            grid = ArrayField(ArrayField(models.CharField(max_length=10)))

            class Meta:
                app_label = "arrays"

        with connections[pg.ALIAS].schema_editor() as editor:
            editor.create_model(Matrix)
        rows = Matrix.objects.using(pg.ALIAS)
        entry = rows.create(values=[1, 2], grid=[["one"], ["two"]])

        @sync_to_async
        def read():
            item = rows.get(pk=entry.pk)
            assert item.values == [1, 2] and item.grid == [["one"], ["two"]]
            assert list(rows.filter(values__isnull=False).values_list("grid", flat=True)) == [item.grid]
            return threading.get_ident()

        @api.get("/arrays")
        async def arrays():
            owner = threading.get_ident()
            with trace_compilation() as calls:
                worker = await read()
            assert worker != owner
            assert [thread for name, thread in calls if name == "SQLCompiler"] == [owner, owner]
            return {"ok": True}

        with TestClient(api) as client:
            response = client.get("/arrays")
            assert response.status_code == 200, response.text
            assert response.json() == {"ok": True}


@pytest.mark.parametrize("replacement", ["column", "element", "descriptor", "type"])
def test_a_live_array_hook_stays_on_the_django_thread(on_loop, monkeypatch, replacement):
    api = BoltAPI()

    with isolate_apps():

        class Record(models.Model):
            items = ArrayField(models.IntegerField())

            class Meta:
                app_label = "arrays"

        with connections[pg.ALIAS].schema_editor() as editor:
            editor.create_model(Record)
        rows = Record.objects.using(pg.ALIAS)
        rows.create(items=[1])
        column = Record._meta.get_field("items")
        element = column.base_field
        seen = []

        @sync_to_async
        def read():
            items = rows.annotate(copy=models.Value([2, 3], output_field=column))
            assert list(items.values_list("copy", flat=True)) == [[2, 3]]
            return threading.get_ident()

        @api.get("/hook")
        async def hook():
            owner = threading.get_ident()
            with trace_compilation() as calls:
                assert await read() != owner
            assert [thread for name, thread in calls if name == "SQLCompiler"] == [owner]
            with monkeypatch.context() as patch, trace_compilation() as calls:
                if replacement == "descriptor":

                    def base(field):
                        seen.append(threading.get_ident())
                        return element

                    patch.setattr(ArrayField, "base_field", property(base), raising=False)
                else:
                    if replacement == "type":
                        target, method = models.IntegerField, "db_type"
                    else:
                        target, method = (column if replacement == "column" else element), "get_db_prep_value"
                    original = getattr(target, method)

                    def wrapped(*args, **kwargs):
                        seen.append(threading.get_ident())
                        return original(*args, **kwargs)

                    patch.setattr(target, method, wrapped)
                worker = await read()
            assert worker != owner
            assert set(seen) == {worker}
            assert [thread for name, thread in calls if name == "SQLCompiler"] == [worker]
            return {"ok": True}

        with TestClient(api) as client:
            response = client.get("/hook")
            assert response.status_code == 200, response.text
            assert response.json() == {"ok": True}


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_django_compiles_postgres_field_projections_on_the_loop(on_loop):
    api = BoltAPI()

    @sync_to_async
    def read():
        names = Author.objects.using(pg.ALIAS).filter(name="Ada")
        return list(
            names.annotate(
                keywords=models.expressions.RawSQL("to_tsvector('simple', 'Django')", (), SearchVectorField()),
                term=models.expressions.RawSQL("to_tsquery('simple', 'Django')", (), SearchQueryField()),
                metadata=models.Value(None, output_field=HStoreField()),
                records=models.expressions.RawSQL("NULL", (), ArrayField(HStoreField())),
            ).values_list("keywords", "term", "metadata", "records")
        )

    @api.get("/search")
    async def search():
        with trace_compilation() as calls:
            assert await read() == [("'django':1", "'django'", None, None)]
        assert [thread for name, thread in calls if name == "SQLCompiler"] == [threading.get_ident()]
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/search")
        assert response.status_code == 200, response.text
        assert response.json() == {"ok": True}


def test_array_cast_respects_element_type_parameters(on_loop):
    api = BoltAPI()
    seen = []
    output = ArrayField(models.CharField(max_length=5))

    class Length:
        def __str__(self):
            seen.append(threading.get_ident())
            return "5"

    @sync_to_async
    def read():
        rows = Author.objects.using(pg.ALIAS).filter(name="Ada")
        assert list(
            rows.annotate(words=models.Value(["abc"], output_field=output)).values_list("words", flat=True)
        ) == [["abc"]]
        return threading.get_ident()

    @api.get("/type")
    async def column_type():
        owner = threading.get_ident()
        with trace_compilation() as calls:
            assert await read() != owner
        assert [thread for name, thread in calls if name == "SQLCompiler"] == [owner]
        output.base_field.max_length = Length()
        with trace_compilation() as calls:
            worker = await read()
        assert worker != owner
        assert set(seen) == {worker}
        assert [thread for name, thread in calls if name == "SQLCompiler"] == [worker]
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/type")
        assert response.status_code == 200, response.text
        assert response.json() == {"ok": True}
