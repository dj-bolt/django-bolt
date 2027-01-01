"""Writes spanning inherited tables commit the changes for the original matching keys."""

from __future__ import annotations

from datetime import date

import pytest
from asgiref.sync import sync_to_async
from django.db import connections, models, transaction
from django.db.models import Count, F, OuterRef, Subquery, Value, Window
from django.db.models.functions import Lower, RowNumber
from django.db.models.lookups import In
from django.db.models.sql import InsertQuery, UpdateQuery
from django.db.transaction import TransactionManagementError
from django.test import override_settings
from django.test.utils import isolate_apps, register_lookup

from django_bolt import BoltAPI, _orm_resolved, async_orm
from tests.test_models import Tag

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check
from .test_loop_nested_locks import compiled_natively

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@pytest.fixture
def writes(on_loop, monkeypatch):
    compiled = []
    original = _orm_resolved.compile_statement

    def trace(compiler, **kwargs):
        statement = original(compiler, **kwargs)
        if statement and isinstance(compiler.query, (UpdateQuery, InsertQuery)):
            compiled.append((type(compiler.query), compiler.query.model))
        return statement

    monkeypatch.setattr(_orm_resolved, "compile_statement", trace)
    with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True):
        yield compiled
    async_orm.configure()


@pytest.mark.parametrize("text", [True, False])
@isolate_apps("tests")
def test_inherited_updates_preserve_grouping_and_window_predicates(writes, text):
    class Product(models.Model):
        code = models.CharField(primary_key=True, max_length=30) if text else models.BigIntegerField(primary_key=True)
        stock = models.IntegerField(default=0)

        class Meta:
            app_label = "tests"

    class Book(Product):
        pages = models.IntegerField()

        class Meta:
            app_label = "tests"

    class Sale(models.Model):
        book = models.ForeignKey(Book, on_delete=models.CASCADE, related_name="sales")

        class Meta:
            app_label = "tests"

    with connections[pg.ALIAS].schema_editor() as editor:
        for model in (Product, Book, Sale):
            editor.create_model(model)
    books = Book.objects.using(pg.ALIAS)
    keys = ["A'%s", "B", "C"] if text else [2**40, 2**40 + 1, 2**40 + 2]
    for key, pages in zip(keys, [7, 3, 1], strict=True):
        books.create(code=key, pages=pages)
    Sale.objects.using(pg.ALIAS).bulk_create([Sale(book_id=key) for key in (keys[0], keys[0], keys[1])])

    @sync_to_async
    def work():
        def values():
            return list(books.order_by("code").values_list("stock", "pages"))

        with transaction.atomic(using=pg.ALIAS):
            writes.clear()
            popular = books.alias(total=Count("sales")).filter(total__gt=1, pages=7)
            assert popular.update(stock=17, pages=0) == 1
            assert popular.update(stock=-1, pages=-1) == 0
            assert values() == [(17, 0), (0, 3), (0, 1)]
            ranked = books.annotate(position=Window(RowNumber(), order_by=F("pages").desc()))
            assert ranked.filter(position=1).update(stock=25, pages=23) == 1
            # Repeated matches in the extra table still identify a single book.
            extra = books.extra(select={"unused": "1"}, tables=[Tag._meta.db_table])
            assert extra.filter(pk=keys[2]).update(stock=31, pages=11) == 1
            assert values() == [(17, 0), (25, 23), (31, 11)]
            assert writes == [(UpdateQuery, Book), (UpdateQuery, Product)] * 3
            transaction.set_rollback(True, using=pg.ALIAS)
        assert values() == [(0, 7), (0, 3), (0, 1)]

    api = BoltAPI()

    @api.get("/read")
    async def read():
        await work()
        return {"ok": True}

    check(api)


@isolate_apps("tests")
def test_updates_follow_a_relational_primary_key_to_its_scalar_value(writes):
    class Day(models.Model):
        date = models.DateField(unique=True)

        class Meta:
            app_label = "tests"

    class Report(models.Model):
        day = models.OneToOneField(Day, primary_key=True, to_field="date", on_delete=models.CASCADE)
        published = models.BooleanField(default=False)

        class Meta:
            app_label = "tests"

    class Summary(Report):
        total = models.IntegerField()

        class Meta:
            app_label = "tests"

    with connections[pg.ALIAS].schema_editor() as editor:
        for model in (Day, Report, Summary):
            editor.create_model(model)
    summaries = Summary.objects.using(pg.ALIAS)
    for index in (1, 2):
        day = Day.objects.using(pg.ALIAS).create(date=date(2026, 1, index))
        summaries.create(day=day, total=index)
    api = BoltAPI()

    @api.get("/read")
    async def read():
        assert await summaries.filter(total=2).aupdate(published=True, total=3) == 1
        assert writes == [(UpdateQuery, Summary), (UpdateQuery, Report)]
        assert [row async for row in summaries.order_by("pk").values_list("published", "total")] == [
            (False, 1),
            (True, 3),
        ]
        return {"ok": True}

    check(api)


@isolate_apps("tests")
def test_parent_insert_and_child_update_expressions(writes):
    class Product(models.Model):
        name = models.CharField(max_length=30)
        stock = models.IntegerField()

        class Meta:
            app_label = "tests"

    class Book(Product):
        pages = models.IntegerField()

        class Meta:
            app_label = "tests"

    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Product)
        editor.create_model(Book)
    api = BoltAPI()

    @api.get("/read")
    async def read():
        books = Book.objects.using(pg.ALIAS)
        first = await books.acreate(name=Lower(Value("BOOK")), stock=Value(3) + 4, pages=10)
        name = books.filter(pk=first.pk).values("name")[:1]
        second = await books.acreate(name=Subquery(name), stock=4, pages=8)
        assert writes == [(InsertQuery, Product), (InsertQuery, Book)] * 2
        writes.clear()
        assert await books.filter(pages=10).aupdate(stock=F("stock") - 1, pages=F("pages") + 2) == 1
        previous = books.filter(pk=OuterRef("pk")).values("pages")[:1]
        assert await books.filter(pk=second.pk).aupdate(stock=5, pages=Subquery(previous) + 1) == 1
        assert [row async for row in books.order_by("pk").values_list("name", "stock", "pages")] == [
            ("book", 6, 12),
            ("book", 5, 9),
        ]
        assert name._result_cache is None
        assert writes == [(UpdateQuery, Book), (UpdateQuery, Product)] * 2
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("name", ["pk", "pk__in", "arithmetic"])
@isolate_apps("tests")
def test_shadowed_parent_key_filter_matches_django(writes, name):
    class Product(models.Model):
        label = models.CharField(max_length=20)
        stock = models.IntegerField(default=0)

        class Meta:
            app_label = "tests"

    class Book(Product):
        pages = models.IntegerField()
        code = models.CharField(max_length=30, default="")

        class Meta:
            app_label = "tests"

    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Product)
        editor.create_model(Book)
    books = Book.objects.using(pg.ALIAS)
    first = books.create(label="first", pages=41)
    second = books.create(label="second", pages=first.pk - int(name == "arithmetic"), code=str([first.pk]))

    def rows():
        return list(books.order_by("pk").values_list("stock", "pages"))

    def exercise():
        # The SELECT freezes first.pk for the parent. The child's pk__in
        # resolves to an alias whose matching column belongs to the second row.
        if name == "arithmetic":
            target = books.alias(pk=F("pages") + 1)
        else:
            target = books.alias(**{name: F("pages" if name == "pk" else "code")})
        with transaction.atomic(using=pg.ALIAS):
            count = target.filter(label="first").update(stock=8, pages=21)
            missing = target.filter(label="missing").update(stock=-1, pages=-1)
            result = rows()
            transaction.set_rollback(True, using=pg.ALIAS)
        assert rows() == [(0, first.pages), (0, second.pages)]
        return count, missing, result

    expected = exercise()
    assert expected == (1, 0, [(8, 41), (0, 21)])
    api = BoltAPI()

    @api.get("/read")
    async def read():
        writes.clear()
        assert await sync_to_async(exercise)() == expected
        assert writes[:2] == [(UpdateQuery, Book), (UpdateQuery, Product)]
        if name == "pk":
            calls = []

            class CustomIn(In):
                def __init__(self, lhs, rhs):
                    calls.append(list(rhs))
                    super().__init__(lhs, rhs)

            with register_lookup(Book._meta.get_field("pages"), CustomIn):
                assert await sync_to_async(exercise)() == expected
            # A registered lookup sees only the two real key lists. No
            # speculative call before either SELECT is allowed.
            assert calls == [[first.pk], []]
        return {"ok": True}

    check(api)


@isolate_apps("tests")
def test_inherited_key_select_checks_the_worker_transaction(writes):
    class Product(models.Model):
        stock = models.IntegerField(default=0)

        class Meta:
            app_label = "tests"

    class Book(Product):
        pages = models.IntegerField()

        class Meta:
            app_label = "tests"

    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Product)
        editor.create_model(Book)
    books = Book.objects.using(pg.ALIAS)
    first = books.create(pages=1)
    books.create(pages=2)

    @sync_to_async
    def exercise():
        target = books.select_for_update(skip_locked=True)

        def rows():
            return list(books.order_by("pk").values_list("stock", "pages"))

        with compiled_natively(), pytest.raises(TransactionManagementError, match="outside of a transaction"):
            target.update(stock=7, pages=9)
        assert rows() == [(0, 1), (0, 2)]
        with transaction.atomic(using=pg.ALIAS), compiled_natively():
            with connections[pg.ALIAS].cursor() as cursor:
                cursor.execute("SET LOCAL lock_timeout = '2s'")
            assert target.update(stock=7, pages=9) == 1
            assert rows() == [(0, 1), (7, 9)]
            assert target.update(stock=8) == 1
            assert rows() == [(0, 1), (8, 9)]
            transaction.set_rollback(True, using=pg.ALIAS)
        assert rows() == [(0, 1), (0, 2)]

    api = BoltAPI()

    @api.get("/read")
    async def read():
        async with async_orm.transaction(pg.ALIAS) as other:
            locked = books.filter(pk=first.pk).select_for_update().values_list("pk", flat=True)
            assert await other.all(locked) == [first.pk]
            await exercise()
        return {"ok": True}

    check(api)
