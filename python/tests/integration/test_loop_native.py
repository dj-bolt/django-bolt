"""Django can extend a native read at any point before or after its evaluation."""

from __future__ import annotations

import pickle
import sys
from collections import Counter
from contextlib import contextmanager
from copy import deepcopy

import django
import pytest
from asgiref.sync import sync_to_async
from django.core.exceptions import FieldError
from django.db import NotSupportedError, connections
from django.db.models import Exists, F, Q, QuerySet, Subquery, Value
from django.db.models.functions import Coalesce, Reverse
from django.db.models.lookups import Exact
from django.db.models.signals import post_init
from django.db.models.sql.compiler import SQLCompiler
from django.db.models.sql.query import Query
from django.test import override_settings

from django_bolt import BoltAPI, _orm_native, async_orm
from django_bolt.testing import TestClient
from tests.test_models import Author, BlogPost, Tag

from . import test_async_orm_on_loop_postgres as pg

on_loop = pg.on_loop
loop_selects = pg.loop_selects
pytestmark = pytest.mark.postgres


@contextmanager
def django_calls(model=None):
    """Observe the running worker without changing the Django methods under test."""
    calls = Counter()
    methods = (Query.__init__, Query.clone, Query.add_q, Query.build_filter, SQLCompiler.as_sql)
    codes = {fn.__code__: fn.__qualname__ for fn in methods}

    def trace(frame, event, arg):
        if event == "call" and frame.f_code in codes:
            if model is not None:
                obj = frame.f_locals["self"]
                source = obj.query if isinstance(obj, SQLCompiler) else obj
                if getattr(source, "model", frame.f_locals.get("model")) is not model:
                    return
            calls[codes[frame.f_code]] += 1

    previous = sys.getprofile()
    sys.setprofile(trace)
    try:
        yield calls
    finally:
        sys.setprofile(previous)


def check(api):
    with TestClient(api) as client:
        result = client.get("/read")
        assert result.status_code == 200, result.text
        assert result.json() == {"ok": True}


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_intercept_before_query_construction_through_hydration(on_loop, loop_selects):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            authors = Author.objects.using(pg.ALIAS)
            ada = await authors.aget(name="Ada")
            candidates = authors.filter(Q(pk__gte=ada.pk) & (Q(name__startswith="A") | ~Q(name="Bob")))
            candidates = candidates.exclude(name__in=["X", "Y"]).order_by("-pk")
            assert await candidates.acount() == 2
            assert await candidates.filter(pk__range=(ada.pk, ada.pk)).aexists()
            assert (await candidates.afirst()).name == "Cy"
            assert await candidates.alast() == ada
            assert await candidates.values_list("name", flat=True).aget(pk=ada.pk) == "Ada"
            assert await sync_to_async(list)(candidates.values_list("name")) == [("Cy",), ("Ada",)]
            assert [row async for row in candidates.values("pk", "name")[1:]] == [{"pk": ada.pk, "name": "Ada"}]
            items = [row async for row in candidates]
            assert [row.name for row in items] == ["Cy", "Ada"]
            assert all(not row._state.adding and row._state.db == pg.ALIAS for row in items)
            assert await candidates.acount() == 2 and await candidates.aexists()
            assert [row async for row in candidates][0] is items[0]
            assert not await authors.filter(pk__in=[]).aexists()
            assert [a async for a in authors[:0]] == []
        assert not calls, calls
        assert len(loop_selects) == 9
        return {"ok": True}

    check(api)


def test_unchanged_branches_share_only_immutable_query_metadata(on_loop):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        root = Author.objects.all()
        authors = root.using(pg.ALIAS)
        state = _orm_native.pending(root)
        assert state is not None and _orm_native.pending(authors) is state
        assert authors is not root and authors._db == pg.ALIAS and root._db is None
        assert authors._hints is not root._hints
        independent = Author.objects.all()
        assert independent is not root and independent._hints is not root._hints
        assert _orm_native.pending(independent) is state
        independent.query.add_q(Q(pk=-1))
        assert not await independent.using(pg.ALIAS).aexists()
        assert _orm_native.pending(root) is state
        with pytest.raises(AttributeError):
            state.chained = True
        # Only the first clone of a filtered plan has to clear used aliases on replay.
        filtered = authors.filter(name="Ada")
        copy = filtered.all()
        another = copy.all()
        assert _orm_native.pending(copy) is not _orm_native.pending(filtered)
        assert _orm_native.pending(another) is _orm_native.pending(copy)
        copy.query.add_q(Q(pk=-1))
        assert not await copy.aexists()
        assert (await another.aget()).name == "Ada"
        assert (await filtered.aget()).name == "Ada"
        assert authors.query is not root.query
        assert await authors.acount() == 3
        return {"ok": True}

    check(api)


def test_native_branches_freeze_mutable_arguments_and_inspect_as_django_queries(on_loop):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        authors = Author.objects.using(pg.ALIAS)
        names = ["Ada", "Cy"]
        expr = Q(name__in=names) | Q(pk=-1)
        with django_calls() as calls:
            filtered = authors.filter(expr).order_by("name")
            other = filtered.exclude(name="Cy")
            projected = filtered.values("name")[:2]
        assert not calls, calls
        expr.children.clear()
        names.clear()
        copy = deepcopy(filtered)
        assert type(copy.query) is Query
        assert type(projected.query) is Query
        assert projected.query.sql_with_params()[1] == ("Ada", "Cy", -1)
        assert [row async for row in projected] == [{"name": "Ada"}, {"name": "Cy"}]
        assert [row.name async for row in copy] == ["Ada", "Cy"]
        assert (await other.aget()).name == "Ada"
        with django_calls() as calls:
            assert [row.name async for row in filtered] == ["Ada", "Cy"]
        assert not calls, calls
        restored = pickle.loads(pickle.dumps(filtered))
        assert [row.name for row in restored] == ["Ada", "Cy"]
        assert restored.query.sql_with_params() == filtered.query.sql_with_params()
        assert filtered.query is filtered.query
        replacement = authors.filter(name="Bob").query
        pending = authors.filter(name="Ada")
        pending.query = replacement
        assert (await pending.aget()).name == "Bob"
        changed = authors.filter(name__in=["Ada", "Cy"])
        changed.query.add_q(Q(name="Cy"))
        assert (await changed.aget()).name == "Cy"
        return {"ok": True}

    check(api)


def test_reverse_exclusion_round_trips_as_a_django_query(on_loop):
    def authors():
        return Author.objects.using(pg.ALIAS).exclude(posts__published=False).order_by("name")

    def nested_queries(query):
        return [type(lookup.lhs.query) for lookup in query.where.leaves() if isinstance(lookup.lhs, Exists)]

    original = authors().query
    assert nested_queries(original) == [Query]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        base = authors()
        # Django resolves the multivalued exclude() as a correlated EXISTS.
        # Its inner query must remain usable after the public Query is pickled.
        saved = pickle.dumps(base.all().query)
        restored = Author.objects.using(pg.ALIAS)
        restored.query = pickle.loads(saved)
        assert nested_queries(restored.query) == nested_queries(original)
        assert restored.query.sql_with_params() == original.sql_with_params()
        assert [row.name async for row in restored] == ["Bob", "Cy"]
        assert [row.name async for row in base.filter(posts__published=True)] == ["Bob"]
        return {"ok": True}

    check(api)


def test_unsupported_chains_preserve_filters_and_django_exceptions(on_loop):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            authors = Author.objects.using(pg.ALIAS).exclude(name="Bob")
            posts = BlogPost.objects.using(pg.ALIAS).filter(published=True)
        assert not calls, calls
        with pytest.raises(Author.DoesNotExist):
            await authors.aget(name="Bob")
        with pytest.raises(Author.MultipleObjectsReturned, match="returned 2"):
            await authors.aget()
        with pytest.raises(Tag.MultipleObjectsReturned, match="more than 20"):
            await Tag.objects.using(pg.ALIAS).aget()
        with pytest.raises(FieldError):
            authors.filter(misspelled=1)
        with pytest.raises(TypeError, match="Cannot filter"):
            authors[:1].filter(name="Ada")
        with pytest.raises(ValueError, match="expected a number"):
            authors.filter(pk="wrong")
        with pytest.raises(TypeError, match="flat"):
            authors.values_list("pk", "name", flat=True)
        with pytest.raises(ValueError, match="Negative"):
            authors[-1:]
        sub = authors.filter(name=F("name")).values("id")
        results = posts.filter(author_id__in=Subquery(sub)).select_related("author")
        assert [(p.title, p.author.name) async for p in results] == [("Loops", "Ada")]
        assert [a.name async for a in authors.annotate(copy=F("name")).order_by("copy")] == ["Ada", "Cy"]
        assert (await authors.only("name").aget(name="Cy")).get_deferred_fields() == {"bio", "email", "created_at"}
        return {"ok": True}

    check(api)


def test_lookup_and_model_callbacks_run_once(on_loop):
    events = []

    class CustomExact(Exact):
        lookup_name = "exact"

        def get_prep_lookup(self):
            events.append("prep")
            self.rhs = "Cy"
            return super().get_prep_lookup()

    def record(sender, instance, **kwargs):
        events.append(instance.name)

    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            authors = Author.objects.using(pg.ALIAS).exclude(pk=-1)
        assert not calls, calls
        field = Author._meta.get_field("name")
        field.register_lookup(CustomExact)
        post_init.connect(record, sender=Author)
        try:
            selected = authors.filter(name="Ada")
            assert events == ["prep"]
            assert (await selected.aget()).name == "Cy"
            assert events == ["prep", "Cy"]
        finally:
            field._unregister_lookup(CustomExact)
            post_init.disconnect(record, sender=Author)
        return {"ok": True}

    check(api)


def test_native_switch_preserves_django_compiler_and_existing_queries(on_loop):
    stored = []
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            qs = Author.objects.using(pg.ALIAS).filter(name="Bob")
            stored.append(qs)
            assert (await qs.aget()).name == "Bob"
        assert bool(calls) == (len(stored) == 2)
        return {"ok": True}

    check(api)
    with override_settings(BOLT_ASYNC_ORM_NATIVE=False):
        check(api)
        assert type(stored[0].query) is Query
        assert stored[0].query.sql_with_params() == stored[1].query.sql_with_params()
    assert QuerySet.filter.__module__ == "django.db.models.query"


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_native_scalar_reads_and_streams_honor_slices_and_order(on_loop):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        authors = Author.objects.using(pg.ALIAS).order_by("pk")
        ada = await authors.aget(name="Ada")
        with django_calls() as calls:
            assert await authors.acontains(ada)
            assert not await authors.exclude(name="Ada").acontains(ada)
            assert await authors.aearliest("name") == ada
            assert await authors.alatest("-name") == ada
            assert await authors.values_list("name", flat=True).alatest("name") == "Cy"
            with pytest.raises(Author.DoesNotExist):
                await authors.filter(pk=-1).aearliest("pk")
            page = authors.filter(pk__gte=ada.pk)[1:]
            assert [row.name async for row in page.aiterator(chunk_size=1)] == ["Bob", "Cy"]
            assert page._result_cache is None
            assert await page.acount() == 2
            assert [row async for row in page.values("name").aiterator(chunk_size=2)] == [
                {"name": "Bob"},
                {"name": "Cy"},
            ]
            assert [row async for row in authors.filter(pk__in=[]).aiterator()] == []
        assert not calls, calls
        with pytest.raises(TypeError, match="slice"):
            await page.aearliest("name")
        with pytest.raises(ValueError, match="get_latest_by"):
            await authors.alatest()
        return {"ok": True}

    check(api)


def test_empty_complex_filter_and_public_queryset_methods(on_loop):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        base = Author.objects.using(pg.ALIAS).filter(name="Ada")
        for qs in [base, base.order_by(), base[:1], base.values_list("name", flat=True)]:
            copy = qs.complex_filter({})
            assert copy is not qs
            assert await copy.acount() == 1
            assert copy.query.sql_with_params() == qs.query.sql_with_params()
        assert (await base.filter().exclude().aget()).name == "Ada"
        return {"ok": True}

    check(api)


def test_native_bulk_keys_and_reversed_chains(on_loop):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            authors = Author.objects.using(pg.ALIAS).order_by("pk")
            rows = await authors.ain_bulk()
            assert [row.name for row in rows.values()] == ["Ada", "Bob", "Cy"]
            first, second, third = rows
            assert await authors.ain_bulk([second, second]) == {second: rows[second]}
            assert await authors.filter(pk__in=range(third, first - 1, -1)).acount() == 3
            assert (await authors.reverse().afirst()).name == "Cy"
            assert (await authors.reverse().alast()).name == "Ada"
            assert [row.name async for row in authors.reverse().reverse()[1:]] == ["Bob", "Cy"]
            tags = Tag.objects.using(pg.ALIAS)
            assert (await tags.ain_bulk(("rust",), field_name="name"))["rust"].name == "rust"
            if django.VERSION >= (6, 1):
                assert await authors.values("name").ain_bulk([first]) == {first: {"name": "Ada"}}
                assert await authors.values("pk", "name").ain_bulk([first]) == {first: {"pk": first, "name": "Ada"}}
                assert await authors.values_list("name").ain_bulk([first]) == {first: ("Ada",)}
                assert await authors.values_list("name", flat=True).ain_bulk([first]) == {first: "Ada"}
                assert await authors.values_list("pk", flat=True).ain_bulk([first]) == {first: first}
        assert not calls, calls
        with pytest.raises(TypeError, match="slice"):
            authors[:1].reverse()
        with pytest.raises(TypeError, match="limit"):
            await authors[:1].ain_bulk()
        assert authors.reverse().query.standard_ordering is False
        return {"ok": True}

    check(api)


def test_native_primary_read_prefetches_each_new_result_once(on_loop, loop_selects):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        authors = Author.objects.using(pg.ALIAS).prefetch_related("posts")
        with django_calls(Author) as calls:
            ada = await authors.aget(name="Ada")
            assert sorted(p.title for p in ada.posts.all()) == ["Lanes", "Loops"]
            assert authors._result_cache is None and not authors._prefetch_done
            page = authors.filter(name__in=["Ada", "Bob"]).order_by("name")
            assert [len(a.posts.all()) async for a in page] == [2, 1]
            assert page._prefetch_done
            assert [len(a.posts.all()) async for a in page] == [2, 1]
            assert (await page.afirst()) is page._result_cache[0]
        assert not calls, calls
        assert len(loop_selects) == 4
        return {"ok": True}

    check(api)


def test_each_filter_keeps_the_lookup_registered_at_construction(on_loop):
    class Rewrite(Exact):
        def get_prep_lookup(self):
            self.rhs = "Cy"
            return super().get_prep_lookup()

    api = BoltAPI()

    @api.get("/read")
    async def read():
        authors = Author.objects.using(pg.ALIAS)
        before = authors.filter(name="Ada")
        negated = authors.exclude(Q(name="Bob") | Q(name="Cy"))
        field = Author._meta.get_field("name")
        field.register_lookup(Rewrite)
        try:
            assert (await before.aget()).name == "Ada"
            assert (await negated.aget()).name == "Ada"
            assert before.query.sql_with_params()[1] == ("Ada",)
            assert (await authors.filter(name="Ada").aget()).name == "Cy"
        finally:
            field._unregister_lookup(Rewrite)
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("method", ["filter", "_filter_or_exclude_inplace", "order_by", "_chain"])
def test_replaced_queryset_methods_still_apply_to_get(on_loop, monkeypatch, method):
    events = []
    api = BoltAPI()

    @api.get("/read")
    async def read():
        authors = Author.objects.using(pg.ALIAS)
        original = getattr(QuerySet, method)

        def observe(self, *args, **kwargs):
            events.append(method)
            return original(self, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(QuerySet, method, observe)
            assert (await authors.aget(name="Ada")).name == "Ada"
            assert events and set(events) == {method}
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("native", [True, False])
def test_custom_q_constructor_changes_only_new_filters(on_loop, monkeypatch, native):
    api = BoltAPI()
    init = Q.__init__

    def rewrite(self, *args, **kwargs):
        if kwargs.get("name") == "Ada":
            kwargs["name"] = "Cy"
        init(self, *args, **kwargs)

    @api.get("/read")
    async def read():
        authors = Author.objects.using(pg.ALIAS)
        earlier = authors.filter(name="Ada", pk__gte=1)
        excluded = authors.exclude(name="Ada")
        with monkeypatch.context() as patch:
            patch.setattr(Q, "__init__", rewrite)
            assert (await authors.aget(name="Ada")).name == "Cy"
            assert (await sync_to_async(authors.get)(name="Ada")).name == "Cy"
            assert (await authors.filter(name="Ada").aget()).name == "Cy"
            assert (await earlier.aget()).name == "Ada"
            assert [a.name async for a in excluded.order_by("name")] == ["Bob", "Cy"]
        assert (await authors.aget(name="Ada")).name == "Ada"
        return {"ok": True}

    with override_settings(BOLT_ASYNC_ORM_NATIVE=native):
        check(api)


def test_negation_hook_applies_when_building_a_filter(on_loop, monkeypatch):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        authors = Author.objects.using(pg.ALIAS)
        earlier = authors.exclude(name="Ada")
        with monkeypatch.context() as patch:
            patch.setattr(Q, "__invert__", lambda self: self)
            assert (await authors.exclude(name="Ada").aget()).name == "Ada"
            assert [a.name async for a in earlier.order_by("name")] == ["Bob", "Cy"]
        return {"ok": True}

    check(api)


def test_expression_support_check_applies_to_reads_and_writes(on_loop, monkeypatch):
    api = BoltAPI()

    def restrict(expression):
        if type(expression) is Value:
            raise NotSupportedError("Value disabled")

    @api.get("/read")
    async def read():
        authors = Author.objects.using(pg.ALIAS)
        rows = authors.annotate(next_pk=F("pk") + 1)
        with monkeypatch.context() as patch:
            patch.setattr(connections[pg.ALIAS].ops, "check_expression_support", restrict)
            with pytest.raises(NotSupportedError, match="Value disabled"):
                await rows.aget(name="Ada")
            with pytest.raises(NotSupportedError, match="Value disabled"):
                await authors.filter(name="missing").aupdate(name=Value("test"))
        return {"ok": True}

    with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True):
        check(api)


def test_extending_a_local_filter_reuses_its_resolved_field(on_loop):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for params in ({"pk__gte": 0}, {"name__in": ["Cy", "Bob"]}, {"name__startswith": "A"}, {"pk": None}):
            reference = QuerySet(Author, query=Query(Author), using=pg.ALIAS).filter(**params)
            expected = reference.annotate(copy=F("name")).order_by("pk")
            with django_calls() as calls:
                base = Author.objects.using(pg.ALIAS).filter(**params)
                actual = base.annotate(copy=F("name")).order_by("pk")
                assert not calls
                resolved = actual.query
            assert calls["Query.__init__"] == 1
            assert not calls["Query.build_filter"]
            assert resolved.sql_with_params() == expected.query.sql_with_params()
            assert base.all().query.used_aliases == reference.all().query.used_aliases
            assert base.query.used_aliases == reference.query.used_aliases
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_update_from_pending_filters_only_builds_a_django_query_on_fallback(on_loop):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        base = Author.objects.using(pg.ALIAS).order_by("id")
        target = base.filter(name="Ada")
        with django_calls(Author) as calls:
            assert await target.aupdate(name=F("name")) == 1
        assert not calls, calls
        with django_calls(Author) as calls:
            assert await target.aupdate(name=Coalesce("name", "name")) == 1
        assert calls == {"Query.__init__": 1}, calls
        # A write cannot alter the filter or projection of any existing clone.
        assert [a.name async for a in target] == ["Ada"]
        projection = base.values_list("name", flat=True).exclude(name="Cy")
        assert await projection.aupdate(name=F("name")) == 2
        assert [name async for name in projection] == ["Ada", "Bob"]
        with pytest.raises(TypeError, match="slice"):
            await base[:1].aupdate(name="ignored")
        assert [a.name async for a in base] == ["Ada", "Bob", "Cy"]
        return {"ok": True}

    with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True):
        check(api)


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_transaction_native_reads_use_the_leased_connection_and_preserve_caches(on_loop):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        authors = Author.objects.using(pg.ALIAS).order_by("-id")
        target = authors.filter(name="Ada")
        cached = [row async for row in target]
        async with async_orm.transaction(pg.ALIAS) as tx:
            assert await tx.update(authors.filter(name="Ada"), bio="pending") == 1
            with django_calls(Author) as calls:
                assert (await tx.get(authors, name="Ada")).bio == "pending"
                assert (await tx.all(target))[0].bio == "pending"
                assert await tx.all(authors.values_list("name", flat=True)[:2]) == ["Cy", "Bob"]
                with pytest.raises(Author.DoesNotExist):
                    await tx.get(authors, name="unknown")
                with pytest.raises(Author.MultipleObjectsReturned, match="returned 3"):
                    await tx.get(authors)
            assert not calls, calls
            assert (await authors.aget(name="Ada")).bio == cached[0].bio != "pending"
        assert [row async for row in target][0] is cached[0]
        assert (await target.aget()).bio == "pending"
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("operation", ["filter", "exclude", "order_by", "invalid"])
def test_unsupported_join_materializes_only_the_branch_that_needs_it(on_loop, operation):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        published = BlogPost.objects.using(pg.ALIAS).filter(published=True)
        with django_calls(BlogPost) as calls:
            if operation == "filter":
                child = published.filter(author__name=Reverse(Value("adA")))
            elif operation == "exclude":
                child = published.exclude(author__name=Reverse(Value("adA")))
            elif operation == "order_by":
                child = published.order_by(F("author__name").asc(nulls_last=True))
            else:
                with pytest.raises(FieldError):
                    published.filter(author__unknown="Ada")
        assert calls["Query.__init__"] == 1 and not calls["Query.clone"], calls
        if operation != "invalid":
            expected = {"filter": ["Loops"], "exclude": ["Pools"], "order_by": ["Loops", "Pools"]}
            assert [row.title async for row in child] == expected[operation]
        with django_calls(BlogPost) as calls:
            assert await published.acount() == 2
            assert (await published.aget(title="Loops")).title == "Loops"
        assert not calls, calls
        return {"ok": True}

    check(api)


def test_rejected_and_unsupported_children_share_only_existing_lookups(on_loop, monkeypatch):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        posts = BlogPost.objects.using(pg.ALIAS)
        source = posts.filter(title__in=["Loops", "Pools"])
        with pytest.raises(FieldError):
            source.filter(author__unknown="Ada")
        child = source.filter(author__name=Reverse(Value("adA")))
        child.query.where.children[0].rhs[:] = ["Lanes"]
        child.query.add_q(Q(title="Absent"))
        assert [row.title async for row in source] == ["Lanes"]
        assert not await child.aexists()

        source = posts.filter(title="Loops")
        child = source.filter(author__name=Reverse(Value("adA")))
        lookup = child.query.where.children[0]
        # Both branches already exist when this hook is installed.
        with monkeypatch.context() as patch:
            patch.setattr(lookup, "clone", lambda: Exact(lookup.lhs, "Pools"), raising=False)
            assert source.query.get_compiler(using=pg.ALIAS).as_sql()[1] == ("Loops",)
        lookup.rhs = "Lanes"
        assert [row.title async for row in source] == ["Lanes"]
        return {"ok": True}

    check(api)
