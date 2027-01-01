"""Compare MTI assignments with the SQL, parameters and rows Django produces."""

from __future__ import annotations

from datetime import datetime
from threading import get_ident

import pytest
from asgiref.sync import sync_to_async
from django.contrib.postgres.fields import ArrayField, IntegerRangeField
from django.db import connections, models, transaction
from django.db.models import Case, F, Subquery, Value, When
from django.db.transaction import TransactionManagementError
from django.test import override_settings
from django.test.utils import isolate_apps

from django_bolt import BoltAPI, async_orm

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check
from .test_loop_nested_locks import compiled_natively

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@pytest.fixture
def assignments(on_loop):
    with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True), isolate_apps("tests"):

        class Person(models.Model):
            name = models.CharField(max_length=32)

            class Meta:
                app_label = "tests"

        class Document(models.Model):
            title = models.CharField(max_length=32, default="")
            revision = models.IntegerField(default=0)
            editor = models.ForeignKey(Person, null=True, related_name="+", on_delete=models.CASCADE)

            class Meta:
                app_label = "tests"

        class Page(Document):
            owner = models.ForeignKey(Person, null=True, on_delete=models.CASCADE)
            label = models.CharField(max_length=32, default="")
            codes = ArrayField(models.IntegerField())
            span = IntegerRangeField()
            payload = models.BinaryField()
            changed = models.DateTimeField(null=True)

            class Meta:
                app_label = "tests"

        with connections[pg.ALIAS].schema_editor() as editor:
            for model in (Person, Document, Page):
                editor.create_model(model)
        people = Person.objects.using(pg.ALIAS)
        person = people.create(name="Ada")
        pages = Page.objects.using(pg.ALIAS)
        page = pages.create(codes=[3, 8, 13], span=(1, 5), payload=b"old")
        yield pages.filter(pk=page.pk), people.filter(pk=person.pk), person
    async_orm.configure()


def test_inherited_assignments_match_django_and_preserve_lazy_operands(assignments):
    pages, people, person = assignments

    def values(names):
        return {
            "title": names,
            "editor": person,
            "owner": person,
            "codes": F("codes")[1:],
            "span": F("span"),
            "payload": Value(b"new"),
        }

    def result():
        return pages.values_list("title", "owner_id", "codes", "span", "editor_id", "payload")

    def exercise():
        statements = []

        def trace(execute, sql, params, many, context):
            # psycopg wraps binary values in a fresh adapter on each call.
            statements.append((sql, tuple(getattr(p, "obj", p) for p in params)))
            return execute(sql, params, many, context)

        names = people.values("name")[:1]
        with transaction.atomic(using=pg.ALIAS):
            with connections[pg.ALIAS].execute_wrapper(trace):
                assert pages.update(**values(names)) == 1
            assert names._result_cache is None
            row = result().get()
            transaction.set_rollback(True, using=pg.ALIAS)
        assert result().get()[:3] == ("", None, [3, 8, 13])
        return statements, row

    expected, row = exercise()
    assert len(expected) == 3
    assert row[:3] == ("Ada", person.pk, [8, 13])
    assert row[-2:] == (person.pk, b"new")
    api = BoltAPI()

    @sync_to_async
    def worker():
        with compiled_natively():
            return exercise()

    @api.get("/read")
    async def read():
        assert await worker() == (expected, row)
        names = people.values("name")[:1]
        assert await pages.aupdate(**values(names)) == 1
        assert names._result_cache is None
        assert await result().aget() == row
        return {"ok": True}

    check(api)


@override_settings(USE_TZ=True)
def test_inherited_locking_assignments_use_the_worker_connection(assignments):
    pages, people, _ = assignments
    api = BoltAPI()

    @sync_to_async
    def worker():
        locked = people.select_for_update().values("name")[:1]
        label = Case(When(label="", then=Subquery(locked)), default=Value("missing"))
        with compiled_natively(), pytest.raises(TransactionManagementError, match="outside of a transaction"):
            pages.update(revision=2, label=label)
        with transaction.atomic(using=pg.ALIAS), compiled_natively():
            # A speculative render must not prepare the CASE value. Its
            # naive timestamp emits one warning when Django adapts it.
            changed = Case(When(label="", then=Value(datetime(2026, 1, 1))), default=F("changed"))
            with pytest.warns(RuntimeWarning, match="naive datetime") as warnings:
                assert pages.update(title=locked, label=label, changed=changed) == 1
            assert len(warnings) == 1
            assert locked._result_cache is None
            assert pages.values_list("title", "label").get() == ("Ada", "Ada")
            transaction.set_rollback(True, using=pg.ALIAS)
        assert pages.values_list("title", "label", "revision").get() == ("", "", 0)

    @api.get("/read")
    async def read():
        await worker()
        return {"ok": True}

    check(api)


def test_inherited_relation_preparation_stays_on_the_worker(assignments, monkeypatch):
    pages, people, person = assignments
    calls = []
    api = BoltAPI()

    def prepare(obj, field):
        calls.append(get_ident())
        return models.Model.prepare_database_save(obj, field)

    monkeypatch.setattr(type(person), "prepare_database_save", prepare)

    @api.get("/read")
    async def read():
        names = people.values("name")[:1]
        assert await pages.aupdate(revision=5, editor=person, title=names, label="updated") == 1
        assert len(calls) == 1 and calls[0] != get_ident()
        assert names._result_cache is None
        assert await pages.values_list("revision", "editor_id", "title", "label").aget() == (
            5,
            person.pk,
            "Ada",
            "updated",
        )
        return {"ok": True}

    check(api)
