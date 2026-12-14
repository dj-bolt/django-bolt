"""The opt-in abulk_update path keeps all batches atomic."""

import pytest
from django.core.exceptions import SynchronousOnlyOperation
from django.db import IntegrityError, NotSupportedError, OperationalError, connections, models
from django.db.models.functions import Concat
from django.db.models.lookups import In
from django.test import override_settings
from django.test.utils import register_lookup

from django_bolt import BoltAPI, _orm_bulk_update, async_orm
from django_bolt.testing import TestClient
from tests.test_models import Author, BlogPost, Tag

from . import test_async_orm_on_loop_postgres as pg

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@pytest.fixture
def writes(on_loop, monkeypatch):
    sent = []
    command = async_orm._Pool.command

    async def record(pool, wrapper, sql, params):
        sent.append((sql, params))
        return await command(pool, wrapper, sql, params)

    monkeypatch.setattr(async_orm._Pool, "command", record)
    with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True):
        yield sent
    async_orm.configure()


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_loop_bulk_update_literals_filters_expressions_and_duplicates(writes):
    api = BoltAPI()

    @api.get("/update")
    async def update():
        posts = BlogPost.objects.using(pg.ALIAS).filter(author__name="Ada")
        all_posts = BlogPost.objects.using(pg.ALIAS).order_by("pk")
        async for post in all_posts:
            post.published = False
            post.content = "changed %s '"
        assert await posts.abulk_update(all_posts, ["content", "published"], batch_size=3) == 2
        assert posts._for_write and all_posts._result_cache is not None
        assert [(p.content, p.published) async for p in all_posts.all()] == [
            ("changed %s '", False),
            ("changed %s '", False),
            ("text", True),
        ]
        sql, params = writes[0]
        assert "CASE " in sql and "changed" not in sql and "changed %s '" in params
        first, second, third = all_posts
        first.title = Concat("title", models.Value("!"))
        second.title = "changed"
        duplicate = BlogPost(pk=first.pk, title="ignored")
        missing = BlogPost(pk=500, title="missing")
        assert await posts.abulk_update((first, second, duplicate, missing), ["title"]) == 2
        assert [p.title async for p in all_posts.all()] == ["Loops!", "changed", "Pools"]
        first.author_id = third.author_id
        assert await posts.abulk_update([first], ["author"]) == 1
        assert await posts.acount() == 1
        assert await posts.none().abulk_update([first], ["author"]) == 0
        assert len(writes) == 3
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/update").json() == {"ok": True}


def test_loop_bulk_update_errors_are_atomic_and_no_replay(writes, monkeypatch):
    api = BoltAPI()

    @api.get("/once")
    async def once():
        tags = Tag.objects.using(pg.ALIAS).order_by("pk")
        left, right = [t async for t in tags[:2]]
        left.name = right.name = "collision"
        with pytest.raises(IntegrityError):
            await tags.abulk_update([left, right], ["name"])
        assert [t.name async for t in tags[:2]] == ["rust", "django"]
        command = async_orm._Pool.command

        async def drop_result(*args):
            await command(*args)
            raise OperationalError("lost response")

        monkeypatch.setattr(async_orm._Pool, "command", drop_result)
        left.description = Concat("description", models.Value("!"))
        with pytest.raises(OperationalError, match="lost response"):
            await tags.abulk_update([left], ["description"])
        assert (await tags.aget(pk=left.pk)).description == "!"
        assert len(writes) == 2
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/once").json() == {"ok": True}


@pytest.fixture
def leases(monkeypatch):
    sent = []
    execute = async_orm._Pool._execute_on

    async def record(pool, link, wrapper, sql, params, *, rows, **kwargs):
        sent.append((link, sql.split()[0]))
        return await execute(pool, link, wrapper, sql, params, rows=rows, **kwargs)

    monkeypatch.setattr(async_orm._Pool, "_execute_on", record)
    return sent


def test_loop_bulk_update_preserves_django_validation_and_multi_batch_transaction(writes, leases):
    api = BoltAPI()

    class Custom(models.QuerySet):
        def bulk_update(self, objs, fields, batch_size=None):
            return 77

    @api.get("/fallback")
    async def fallback():
        tags = Tag.objects.using(pg.ALIAS).order_by("pk")
        left, right = [t async for t in tags[:2]]
        assert await Custom(model=Tag, using=pg.ALIAS).abulk_update([left], ["name"]) == 77
        left.name = right.name = "collision"
        with pytest.raises(IntegrityError):
            await tags.abulk_update([left, right], ["name"], batch_size=1)
        assert [op for _, op in leases] == ["BEGIN", "UPDATE", "UPDATE", "ROLLBACK"]
        assert all(link is leases[0][0] for link, _ in leases)
        assert [t.name async for t in tags[:2]] == ["rust", "django"]
        with pytest.raises(ValueError, match="primary key fields"):
            await tags.abulk_update([left], ["id"])
        with pytest.raises(ValueError, match="primary key set"):
            await tags.abulk_update([Tag()], ["name"])
        with pytest.raises(ValueError, match="Batch size"):
            await tags.abulk_update([left], ["name"], batch_size=0)
        post = BlogPost(pk=1, author=Author())
        with pytest.raises(ValueError, match="unsaved related object"):
            await BlogPost.objects.using(pg.ALIAS).abulk_update([post], ["author"])
        assert await tags.abulk_update([], ["name"]) == 0
        with connections[pg.ALIAS].execute_wrapper(
            lambda execute, sql, params, many, ctx: execute(sql, params, many, ctx)
        ):
            assert await tags.abulk_update([left], ["name"]) == 1
        assert writes == []
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/fallback").json() == {"ok": True}


def test_loop_bulk_update_disabled(on_loop):
    with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=False):
        async_orm.configure()
        assert models.QuerySet.abulk_update is _orm_bulk_update._abulk_update


class Reserved(models.Model):
    key = models.BigAutoField(primary_key=True, db_column="order")
    text = models.CharField(max_length=80, db_column="select", null=True)
    number = models.IntegerField(null=True)

    class Meta:
        app_label = "django_bolt"


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_loop_bulk_update_reserved_names_null_casts_and_first_duplicate(writes):
    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Reserved)
    qs = Reserved.objects.using(pg.ALIAS).order_by("pk")
    left, right = qs.bulk_create([Reserved(number=1), Reserved(number=2)])
    api = BoltAPI()

    @api.get("/nullable")
    async def nullable():
        left.number = right.number = None
        left.text = "first"
        other = Reserved(pk=left.pk, text="ignored")
        assert await qs.abulk_update([left, other, right], ["text", "number"]) == 2
        assert [row async for row in qs.values_list("text", "number")] == [("first", None), (None, None)]
        assert len(writes) == 1 and 'CASE "order" WHEN %s THEN' in writes[0][0]
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/nullable").json() == {"ok": True}


class CompositeEntry(models.Model):
    pk = models.CompositePrimaryKey("tenant", "number")
    tenant = models.IntegerField()
    number = models.IntegerField()
    count = models.IntegerField()

    class Meta:
        app_label = "django_bolt"


def test_loop_bulk_update_composite_keys_and_pre_send_fallback(writes, monkeypatch):
    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(CompositeEntry)
    qs = CompositeEntry.objects.using(pg.ALIAS).order_by("tenant", "number")
    batch = qs.bulk_create([CompositeEntry(tenant=n, number=1, count=n) for n in (1, 2)])
    api = BoltAPI()

    @api.get("/composite")
    async def composite():
        for item in batch:
            item.count = models.F("count") + 1
        assert await qs.abulk_update(batch, ["count"]) == 2
        assert [row.count async for row in qs.all()] == [2, 3]
        assert len(writes) == 1

        async def unavailable(*args):
            return None

        monkeypatch.setattr(async_orm._Pool, "command", unavailable)
        assert await qs.abulk_update(batch, ["count"]) == 2
        assert [row.count async for row in qs.all()] == [3, 4]
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/composite").json() == {"ok": True}


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
@pytest.mark.parametrize("backend_limit", [False, True])
def test_loop_bulk_update_batch_boundaries_duplicate_counts_and_expressions(writes, leases, monkeypatch, backend_limit):
    api = BoltAPI()

    @api.get("/batches")
    async def batches():
        qs = Tag.objects.using(pg.ALIAS).order_by("pk")
        first, second = [t async for t in qs[:2]]
        first.name = "first"
        first.description = "kept"
        duplicate = Tag(pk=first.pk, name="ignored", description="ignored")
        later = Tag(pk=first.pk, name="later", description=Concat("description", models.Value("!")))
        size = 2
        if backend_limit:
            size = 6
            monkeypatch.setattr(connections[pg.ALIAS].ops, "bulk_batch_size", lambda _fields, _objs: 2)
        # The first duplicate wins in each batch and counts again in the next.
        assert await qs.abulk_update([first, duplicate, later, second], ["name", "description"], batch_size=size) == 3
        assert [(t.name, t.description) async for t in qs[:2]] == [("later", "kept!"), ("django", "")]
        assert [op for _, op in leases] == ["BEGIN", "UPDATE", "UPDATE", "COMMIT"]
        assert all(link is leases[0][0] for link, _ in leases)
        assert writes == []
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/batches").json() == {"ok": True}


def test_loop_bulk_update_preflight_and_no_retry_after_send(writes, leases, monkeypatch):
    api = BoltAPI()

    @api.get("/preflight")
    async def preflight():
        qs = Tag.objects.using(pg.ALIAS).order_by("pk")
        items = [t async for t in qs[:2]]
        for obj in items:
            obj.description = Concat("description", models.Value("!"))
        compile_batch = _orm_bulk_update._statement

        def refuse_last(queryset, wrapper, batch, fields):
            if batch[0] is items[1]:
                return None
            return compile_batch(queryset, wrapper, batch, fields)

        with monkeypatch.context() as patch:
            patch.setattr(_orm_bulk_update, "_statement", refuse_last)
            assert await qs.abulk_update(items, ["description"], batch_size=1) == 2
        assert not leases and not writes
        assert [t.description async for t in qs[:2]] == ["!", "!"]
        execute = async_orm._Pool._execute_on

        async def lose_result(pool, link, wrapper, sql, params, *, rows, **kwargs):
            result = await execute(pool, link, wrapper, sql, params, rows=rows, **kwargs)
            if sql.startswith("UPDATE "):
                raise SynchronousOnlyOperation("already sent")
            return result

        monkeypatch.setattr(async_orm._Pool, "_execute_on", lose_result)
        with pytest.raises(SynchronousOnlyOperation, match="already sent"):
            await qs.abulk_update(items, ["description"], batch_size=1)
        assert [op for _, op in leases] == ["BEGIN", "UPDATE", "ROLLBACK"]
        assert [t.description async for t in qs[:2]] == ["!", "!"]
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/preflight").json() == {"ok": True}


def test_loop_bulk_update_atomic_savepoint_and_unsupported_fallback(writes, leases):
    api = BoltAPI()

    @api.get("/atomic")
    async def atomic():
        qs = Tag.objects.using(pg.ALIAS).order_by("pk")
        left, right = [t async for t in qs[:2]]
        async with async_orm.atomic(using=pg.ALIAS):
            left.description = right.description = "saved"
            assert await qs.abulk_update([left, right], ["description"], batch_size=1) == 2
            left.name = right.name = "collision"
            with pytest.raises(IntegrityError):
                await qs.abulk_update([left, right], ["name"], batch_size=1)
            with pytest.raises(NotSupportedError):
                await qs.abulk_update(iter([left, right]), ["name"], batch_size=1)
        assert [(t.name, t.description) async for t in qs[:2]] == [("rust", "saved"), ("django", "saved")]
        assert all(link is leases[0][0] for link, _ in leases)
        operations = [op for _, op in leases]
        assert operations.count("UPDATE") == 4
        assert operations.count("SAVEPOINT") == 2
        assert operations[0] == "BEGIN" and operations[-1] == "COMMIT"
        assert not writes
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/atomic").json() == {"ok": True}


def test_loop_bulk_update_no_replay_after_commit(writes, leases, monkeypatch):
    api = BoltAPI()
    execute = async_orm._Pool._execute_on

    async def lose_commit(pool, link, wrapper, sql, params, *, rows, **kwargs):
        result = await execute(pool, link, wrapper, sql, params, rows=rows, **kwargs)
        if sql == "COMMIT":
            raise NotSupportedError("commit result lost")
        return result

    monkeypatch.setattr(async_orm._Pool, "_execute_on", lose_commit)

    @api.get("/commit")
    async def commit():
        qs = Tag.objects.using(pg.ALIAS).order_by("pk")
        items = [t async for t in qs[:2]]
        for obj in items:
            obj.description = Concat("description", models.Value("!"))
        with pytest.raises(NotSupportedError, match="commit result lost"):
            await qs.abulk_update(items, ["description"], batch_size=1)
        assert [t.description async for t in qs[:2]] == ["!", "!"]
        assert [op for _, op in leases] == ["BEGIN", "UPDATE", "UPDATE", "COMMIT"]
        assert not writes
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/commit").json() == {"ok": True}


def test_loop_bulk_update_independent_inside_explicit_transaction(writes, leases):
    api = BoltAPI()

    @api.get("/independent")
    async def independent():
        qs = Tag.objects.using(pg.ALIAS).order_by("pk")
        items = [t async for t in qs[:2]]
        for obj in items:
            obj.description = "independent"
        with pytest.raises(RuntimeError, match="outer"):
            async with async_orm.transaction(using=pg.ALIAS):
                assert await qs.abulk_update(items, ["description"], batch_size=1) == 2
                raise RuntimeError("outer")
        assert [t.description async for t in qs[:2]] == ["independent", "independent"]
        assert [op for _, op in leases] == ["BEGIN", "ROLLBACK"]
        assert not writes
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/independent").json() == {"ok": True}


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_loop_bulk_update_prepared_keys_respect_filters_and_overrides(writes, monkeypatch):
    api = BoltAPI()
    batches = []
    process = _orm_bulk_update._PreparedIn.batch_process_rhs

    def record(lookup, compiler, connection, rhs=None):
        batches.append(tuple(rhs))
        return process(lookup, compiler, connection, rhs)

    class MatchNone(In):
        def as_sql(self, compiler, connection):
            return "FALSE", ()

    monkeypatch.setattr(_orm_bulk_update._PreparedIn, "batch_process_rhs", record)

    @api.get("/keys")
    async def keys():
        qs = Tag.objects.using(pg.ALIAS).order_by("pk")
        first, second = [t async for t in qs[:2]]
        # Exercise the Django compiler's prepared-key path on a materialized Query.
        assert not qs.query.where
        first.description = "one"
        second.description = "two"
        assert await qs.abulk_update([first, second, first], ["description"]) == 2
        assert batches == [(first.pk, second.pk)]
        assert not qs.query.where
        first.description = "new"
        second.description = "ignored"
        with register_lookup(Tag._meta.pk, MatchNone):
            assert await qs.abulk_update([first, second], ["description"]) == 0
        assert await qs.filter(name="rust").abulk_update([first, second], ["description"]) == 1
        assert [t.description async for t in qs[:2]] == ["new", "two"]
        assert batches == [(first.pk, second.pk)]
        assert len(writes) == 3
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/keys").json() == {"ok": True}
