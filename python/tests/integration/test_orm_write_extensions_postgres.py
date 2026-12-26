"""Use the real Django worker, connection, custom adapters and PostgreSQL."""

from __future__ import annotations

import json
import threading

import django
import pytest
from asgiref.sync import sync_to_async
from django.db import connections, models, transaction
from django.db.models.sql import InsertQuery, UpdateQuery
from django.test import override_settings
from django.test.utils import isolate_apps

from django_bolt import BoltAPI, _orm_resolved, async_orm
from tests.integration import test_async_orm_on_loop_postgres as pg
from tests.integration.test_loop_native import check

on_loop = pg.on_loop
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True),
]


@isolate_apps()
def test_custom_placeholders_run_on_the_owner_and_write_once(on_loop, monkeypatch):
    phases = []
    renders = []

    def record(name):
        phases.append((name, threading.get_ident()))

    class Shift(models.IntegerField):
        def pre_save(self, obj, add):
            record("save")
            return super().pre_save(obj, add)

        def get_prep_value(self, value):
            record("prepare")
            return super().get_prep_value(value) + 2

        def get_placeholder(self, value, compiler, connection):
            assert connection is connections[pg.ALIAS]
            record("sql")
            return "(%s + 1)"

        def get_placeholder_sql(self, value, compiler, connection):
            assert connection is compiler.connection is connections[pg.ALIAS]
            record("sql")
            return "(%s + %s)", (value, 1)

    class Encoder(json.JSONEncoder):
        def encode(self, value):
            record("encode")
            return super().encode(value)

    class Entry(models.Model):
        score = Shift()
        data = models.JSONField(encoder=Encoder, null=True)

        class Meta:
            app_label = "write_extensions"

    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Entry)

    compile_statement = _orm_resolved.compile_statement

    def trace(compiler, **kwargs):
        sql = compile_statement(compiler, **kwargs)
        if sql is not None and compiler.query.model is Entry and isinstance(compiler.query, (InsertQuery, UpdateQuery)):
            assert kwargs.get("extensions")
            renders.append((type(compiler.query), threading.get_ident()))
        return sql

    monkeypatch.setattr(_orm_resolved, "compile_statement", trace)

    @sync_to_async
    def work():
        worker = threading.get_ident()
        entries = Entry.objects.using(pg.ALIAS)
        first = entries.create(score=4, data={"n": 2})
        assert first.pk is not None
        stored = entries.get(pk=first.pk)
        assert (stored.score, stored.data) == (7, {"n": 2})
        assert entries.filter(pk=first.pk).update(score=8) == 1
        assert entries.get(pk=first.pk).score == 11
        # Model._save_table() checks for returned expressions in 6.0+,
        # calling pre_save() once before the compiler sees the objects.
        saves = ("save", "save") if django.VERSION >= (6, 0) else ("save",)
        assert phases == [(name, worker) for name in (*saves, "prepare", "sql", "encode", "prepare", "sql")]
        assert renders == [(InsertQuery, worker), (UpdateQuery, worker)]

        # Django owns this transaction. It must see its own uncommitted row
        # and roll it back, without replaying either field or SQL hooks.
        phases.clear()
        with transaction.atomic(using=pg.ALIAS):
            row = entries.create(score=20)
            assert entries.get(pk=row.pk).score == 23
            transaction.set_rollback(True, using=pg.ALIAS)
        assert list(entries.values_list("pk", flat=True)) == [first.pk]
        assert phases == [(name, worker) for name in (*saves, "prepare", "sql")]

    api = BoltAPI()

    @api.get("/read")
    async def read():
        await work()
        return {"ok": True}

    try:
        with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True):
            check(api)
    finally:
        async_orm.configure()


@isolate_apps()
def test_parent_and_child_updates_target_only_the_original_matching_rows(on_loop, monkeypatch):
    class Place(models.Model):
        name = models.CharField(max_length=20)

        class Meta:
            app_label = "write_extensions"

    class Cafe(Place):
        opened = models.BooleanField()

        class Meta:
            app_label = "write_extensions"

    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Place)
        editor.create_model(Cafe)
    cafes = Cafe.objects.using(pg.ALIAS)
    cafes.create(name="match one", opened=True)
    cafes.create(name="match two", opened=True)
    cafes.create(name="match other", opened=False)
    cafes.create(name="untouched", opened=True)
    stages = []
    compile_statement = _orm_resolved.compile_statement

    def trace(compiler, **kwargs):
        sql = compile_statement(compiler, **kwargs)
        if sql is not None and compiler.query.model in (Place, Cafe):
            stages.append((compiler.query.model, sql[0].partition(" ")[0]))
        return sql

    monkeypatch.setattr(_orm_resolved, "compile_statement", trace)

    @sync_to_async
    def work():
        # The child update invalidates the original predicate. The parent
        # update must still rename exactly the same two rows.
        target = cafes.filter(name__startswith="match", opened=True)
        assert target.update(opened=False, name="changed") == 2
        assert stages == [(Cafe, "SELECT"), (Cafe, "UPDATE"), (Place, "UPDATE")]
        stages.clear()
        assert target.update(opened=False, name="no match") == 0
        assert stages == [(Cafe, "SELECT")]
        stages.clear()
        assert cafes.filter(opened=False, name="changed").update(name="parent only") == 2
        assert stages == [(Cafe, "SELECT"), (Cafe, ""), (Place, "UPDATE")]
        assert list(cafes.order_by("pk").values_list("name", "opened")) == [
            ("parent only", False),
            ("parent only", False),
            ("match other", False),
            ("untouched", True),
        ]

    api = BoltAPI()

    @api.get("/read")
    async def read():
        await work()
        return {"ok": True}

    try:
        with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True):
            check(api)
    finally:
        async_orm.configure()


@isolate_apps()
def test_inherited_bulk_update_resolves_case_conditions_in_the_parent_table(on_loop):
    class Product(models.Model):
        name = models.CharField(max_length=30)

        class Meta:
            app_label = "write_extensions"

    class Book(Product):
        pages = models.IntegerField()

        class Meta:
            app_label = "write_extensions"

    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Product)
        editor.create_model(Book)
    books = Book.objects.using(pg.ALIAS)
    books.create(name="first", pages=10)
    books.create(name="second", pages=15)
    books.create(name="untouched", pages=20)

    @sync_to_async
    def work():
        rows = books.order_by("pk")
        with transaction.atomic(using=pg.ALIAS):
            changed = list(rows[:2])
            for obj in changed:
                obj.name += " edition"
                obj.pages += 1
            assert books.bulk_update(changed, ["name", "pages"]) == 2
            assert list(rows.values_list("name", "pages")) == [
                ("first edition", 11),
                ("second edition", 16),
                ("untouched", 20),
            ]
            transaction.set_rollback(True, using=pg.ALIAS)
        assert list(rows.values_list("name", "pages")) == [("first", 10), ("second", 15), ("untouched", 20)]

    api = BoltAPI()

    @api.get("/read")
    async def read():
        await work()
        return {"ok": True}

    try:
        with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True):
            check(api)
    finally:
        async_orm.configure()


@isolate_apps()
def test_inherited_update_freezes_each_parents_own_keys(on_loop, monkeypatch):
    class Person(models.Model):
        name = models.CharField(max_length=20)

        class Meta:
            app_label = "write_extensions"
            ordering = ("name",)

    class Account(models.Model):
        account_id = models.AutoField(primary_key=True)
        balance = models.IntegerField()

        class Meta:
            app_label = "write_extensions"

    class Member(Person, Account):
        active = models.BooleanField()

        class Meta:
            app_label = "write_extensions"

    class Subscriber(Member):
        class Meta:
            app_label = "write_extensions"

    with connections[pg.ALIAS].schema_editor() as editor:
        for model in (Person, Account, Member, Subscriber):
            editor.create_model(model)

    accounts = Account.objects.using(pg.ALIAS)
    members = Member.objects.using(pg.ALIAS)
    subscribers = Subscriber.objects.using(pg.ALIAS)
    unrelated = accounts.create(balance=77)
    first = subscribers.create(name="a", balance=1, active=True)
    second = subscribers.create(name="b", balance=10, active=False)
    assert first.pk != first.account_id
    assert first.pk == unrelated.pk
    assert second.pk == first.account_id

    stages = []
    compile_statement = _orm_resolved.compile_statement

    def trace(compiler, **kwargs):
        sql = compile_statement(compiler, **kwargs)
        if sql is not None and compiler.query.model in (Person, Account, Member, Subscriber):
            stages.append((compiler.query.model, sql[0].partition(" ")[0]))
        return sql

    monkeypatch.setattr(_orm_resolved, "compile_statement", trace)

    @sync_to_async
    def work():
        with transaction.atomic(using=pg.ALIAS):
            assert members.filter(active=True).update(name="updated", active=False, balance=5) == 1
            assert stages == [(Member, "SELECT"), (Member, "UPDATE"), (Person, "UPDATE"), (Account, "UPDATE")]
            stages.clear()
            assert subscribers.filter(name="updated").update(balance=9) == 1
            assert stages == [(Subscriber, "SELECT"), (Subscriber, ""), (Account, "UPDATE")]
            assert list(members.order_by("pk").values_list("name", "active", "balance")) == [
                ("updated", False, 9),
                ("b", False, 10),
            ]
            assert accounts.get(pk=unrelated.pk).balance == 77
            transaction.set_rollback(True, using=pg.ALIAS)
        assert list(accounts.order_by("pk").values_list("balance", flat=True)) == [77, 1, 10]

    api = BoltAPI()

    @api.get("/read")
    async def read():
        await work()
        return {"ok": True}

    try:
        with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True):
            check(api)
    finally:
        async_orm.configure()
