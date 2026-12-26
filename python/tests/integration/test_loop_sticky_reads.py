"""Preserve Django's generated through predicates and alias reuse on list evaluation."""

from __future__ import annotations

from threading import get_ident

import pytest
from asgiref.sync import sync_to_async
from django.db import connections, models
from django.db.models.sql.query import Query
from django.test.utils import isolate_apps, register_lookup

from django_bolt import BoltAPI
from tests.test_models import BlogPost, Tag

from . import test_async_orm_on_loop_postgres as pg
from . import test_loop_direct as direct
from .test_loop_native import check

on_loop = pg.on_loop
handoffs = direct.handoffs
pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_sticky_manager_reads_preserve_the_next_filter(on_loop, handoffs):
    post = BlogPost.objects.using(pg.ALIAS).get(title="Loops")
    tag = Tag.objects.using(pg.ALIAS).get(name="rust")
    pairs = [(post.tags, {"posts__title": "Pools"}), (tag.posts, {"tags__name": "django"})]
    expected = []
    for manager, extra in pairs:
        queryset = manager.all()
        expected.append((list(queryset), list(queryset.filter(**extra))))
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for (manager, extra), (all_rows, filtered) in zip(pairs, expected, strict=True):
            for source in (manager, manager.db_manager(pg.ALIAS)):
                queryset = source.all()
                handoffs.clear()
                result = await sync_to_async(list)(queryset)
                assert sorted(row.pk for row in result) == sorted(row.pk for row in all_rows)
                assert queryset._result_cache == result
                assert not handoffs
                assert [row async for row in queryset.filter(**extra)] == filtered
                assert await sync_to_async(source.all().count)() == len(all_rows)
                assert await sync_to_async(source.all().exists)()
                assert await sync_to_async(source.all().get)(pk=all_rows[0].pk) == all_rows[0]
                assert (await sync_to_async(source.all().first)()) in all_rows
                assert (await sync_to_async(source.all().last)()) in all_rows
        return {"ok": True}

    check(api)


@isolate_apps("tests")
def test_explicit_through_preserves_duplicate_and_nullable_edges(on_loop, handoffs):
    class Reader(models.Model):
        handle = models.CharField(max_length=10, unique=True)

        class Meta:
            app_label = "tests"

    class Paper(models.Model):
        readers = models.ManyToManyField(
            Reader, through="Access", through_fields=("paper", "reader"), related_name="papers"
        )

        class Meta:
            app_label = "tests"

    class Access(models.Model):
        editor = models.ForeignKey(Reader, on_delete=models.CASCADE, related_name="+")
        reader = models.ForeignKey(Reader, null=True, to_field="handle", on_delete=models.CASCADE)
        paper = models.ForeignKey(Paper, on_delete=models.CASCADE)

        class Meta:
            app_label = "tests"

    with connections[pg.ALIAS].schema_editor() as editor:
        for model in (Reader, Paper, Access):
            editor.create_model(model)
    writer = Reader.objects.using(pg.ALIAS).create(handle="editor")
    reader = Reader.objects.using(pg.ALIAS).create(handle="reader")
    paper = Paper.objects.using(pg.ALIAS).create()
    for user in (reader, reader, None):
        Access.objects.using(pg.ALIAS).create(paper=paper, reader=user, editor=writer)
    pairs = [(paper.readers, reader), (reader.papers, paper)]
    for manager, expected in pairs:
        assert list(manager.all()) == [expected, expected]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for manager, expected in pairs:
            handoffs.clear()
            assert await sync_to_async(list)(manager.all()) == [expected, expected]
            assert not handoffs
            assert await sync_to_async(manager.count)() == 2
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("override", ["join", "lookup", "owner", "alias"])
def test_sticky_manager_respects_hooks_and_snapshot_keys(on_loop, handoffs, monkeypatch, override):
    post = BlogPost.objects.using(pg.ALIAS).get(title="Loops")
    expected = list(post.tags.all())
    api = BoltAPI()

    @api.get("/read")
    async def read():
        await sync_to_async(list)(post.tags.all())
        handoffs.clear()
        query = post.tags.db_manager(pg.ALIAS).all()
        loop = get_ident()
        calls = []
        if override == "lookup":
            field = BlogPost._meta.pk

            class Changed(field.get_lookup("exact")):
                def get_prep_lookup(self):
                    calls.append(get_ident())
                    return super().get_prep_lookup()

            with register_lookup(field, Changed):
                result = await sync_to_async(list)(query)
        else:
            if override == "join":
                previous = Query.setup_joins

                def observe(self, *args, **kwargs):
                    calls.append(get_ident())
                    return previous(self, *args, **kwargs)

                monkeypatch.setattr(Query, "setup_joins", observe)
            elif override == "owner":
                post.pk += 100
            else:
                post._state.db = "default"
            result = await sync_to_async(list)(query)
        assert sorted(row.pk for row in result) == sorted(row.pk for row in expected)
        assert handoffs == ["list"]
        if override in ("join", "lookup"):
            assert calls and loop not in calls
        return {"ok": True}

    check(api)


@isolate_apps("tests")
def test_separate_through_manager_count(on_loop):
    calls = []

    class Visible(models.Manager):
        def get_queryset(self):
            calls.append(get_ident())
            return super().get_queryset().filter(active=True)

    class Reader(models.Model):
        class Meta:
            app_label = "tests"

    class Paper(models.Model):
        readers = models.ManyToManyField(Reader, through="Access", related_name="papers")

        class Meta:
            app_label = "tests"

    class Access(models.Model):
        reader = models.ForeignKey(Reader, null=True, on_delete=models.CASCADE)
        paper = models.ForeignKey(Paper, on_delete=models.CASCADE)
        active = models.BooleanField()
        objects = models.Manager()
        visible = Visible()

        class Meta:
            app_label = "tests"
            base_manager_name = "visible"

    with connections[pg.ALIAS].schema_editor() as editor:
        for model in (Reader, Paper, Access):
            editor.create_model(model)
    reader = Reader.objects.using(pg.ALIAS).create()
    paper = Paper.objects.using(pg.ALIAS).create()
    for active in (True, False):
        Access.objects.using(pg.ALIAS).create(paper=paper, reader=reader, active=active)
    Access.objects.using(pg.ALIAS).create(paper=paper, reader=None, active=True)
    for manager in (reader.papers, paper.readers):
        assert manager.count() == 1
        assert manager.all().count() == 2
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for manager in (reader.papers, paper.readers):
            calls.clear()
            assert await sync_to_async(manager.count)() == 1
            assert calls and get_ident() not in calls
            assert await manager.all().acount() == 2
            assert await manager.acount() == 2
        return {"ok": True}

    check(api)
