"""Single-row reads of a filtered QuerySet must use its current predicates."""

from __future__ import annotations

import asyncio

import pytest
from django.db.backends.postgresql import compiler as pg_compiler
from django.db.models import Count, Max, Min, Q
from django.db.models.expressions import OrderBy
from django.db.models.lookups import Exact
from django.db.models.sql.query import Query
from django.test import override_settings
from django.test.utils import register_lookup

from django_bolt import BoltAPI, _orm_native
from tests.test_models import Author, BlogPost, Tag

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check, django_calls

pytestmark = pytest.mark.postgres
on_loop = pg.on_loop
loop_selects = pg.loop_selects


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_private_read_sees_changes_to_a_shared_predicate(on_loop, loop_selects):
    shared = Author.objects.using(pg.ALIAS).filter(name="Ada")
    ordered = shared.order_by("pk")
    parent = shared.query
    condition = parent.where.children[0]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        assert (await shared.aget()).name == "Ada"
        assert (await ordered.afirst()).name == "Ada"
        condition.rhs = "Bob"
        assert (await shared.aget()).name == "Bob"
        assert (await ordered.alast()).name == "Bob"
        with pytest.raises(Author.DoesNotExist):
            await shared.aget(name="Ada")
        parent.add_q(Q(name="Ada"))
        assert await shared.afirst() is None
        assert (await ordered.afirst()).name == "Bob"
        assert shared.query is parent
        assert shared._result_cache is ordered._result_cache is None
        assert [alias for alias, _ in loop_selects] == [pg.ALIAS] * 7
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("projected", [False, True])
def test_private_reads_preserve_an_evaluated_parent(on_loop, projected):
    source = Author.objects.using(pg.ALIAS).filter(name="Ada").order_by("pk")
    if projected:
        source = source.values("pk", "name")
    query = source.query
    lookup = query.where.children[0]
    bob = Author.objects.using(pg.ALIAS).get(name="Bob")
    api = BoltAPI()

    @api.get("/read")
    async def read():
        (ada,) = [row async for row in source]
        cache = source._result_cache
        lookup.rhs = "Bob"
        expected = {"pk": bob.pk, "name": "Bob"} if projected else bob
        assert await source.aget(pk=bob.pk) == expected
        assert await source.alast() == expected
        assert await source.aearliest("pk") == expected
        assert await source.alatest("pk") == expected
        assert await source.aaggregate(n=Count("pk"), last=Max("name")) == {"n": 1, "last": "Bob"}
        lookup.rhs = "missing"
        with pytest.raises(Author.DoesNotExist):
            await source.aget()
        assert await source.alast() is None
        assert await source.afirst() is ada
        assert [row async for row in source] == [ada]
        assert await source.acount() == 1 and await source.aexists()
        assert await source.aaggregate(n=Count("pk"), last=Max("name")) == {"n": 0, "last": None}
        assert source.query is query and source._result_cache is cache
        return {"ok": True}

    check(api)


def test_filtered_terminal_order_limits_and_cardinality(on_loop):
    people = Author.objects.using(pg.ALIAS).filter(pk__gt=0).order_by("-name")
    groups = Tag.objects.using(pg.ALIAS).filter(pk__gte=0)
    posts = BlogPost.objects.using(pg.ALIAS).filter(pk__gt=0).order_by("-title")
    api = BoltAPI()

    @api.get("/read")
    async def read():
        first, last = await asyncio.gather(people.afirst(), people.alast())
        assert (first.name, last.name) == ("Cy", "Ada")
        assert (await people[1:].afirst()).name == "Bob"
        assert (await people[1:2].aget()).name == "Bob"
        assert await people[3:].afirst() is None
        with pytest.raises(Author.MultipleObjectsReturned, match="returned 3"):
            await people.aget()
        with pytest.raises(Tag.MultipleObjectsReturned, match="more than 20"):
            await groups.aget()
        ada = posts.filter(author_id=last.pk)
        assert (await ada.afirst()).title == "Loops"
        assert (await ada.alast()).title == "Lanes"
        assert [p.title async for p in ada] == ["Loops", "Lanes"]
        assert (await people.aget(pk=last.pk)).name == "Ada"
        assert people._result_cache is posts._result_cache is None
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("ordering", [True, False])
def test_late_sql_hook_on_filtered_parent_runs_once(on_loop, monkeypatch, ordering):
    shared = Author.objects.using(pg.ALIAS).filter(pk__gt=0).order_by("name")
    by_name = shared.filter(name="Ada")
    calls = []
    api = BoltAPI()

    def reverse_order(self, compiler, connection, **kwargs):
        calls.append("order")
        return '"name" DESC', ()

    def rewrite(self, compiler, connection, **kwargs):
        calls.append("lookup")
        return '"name" = %s', ("Bob",)

    @api.get("/read")
    async def read():
        assert (await shared.afirst()).name == "Ada"
        assert (await by_name.aget()).name == "Ada"
        with monkeypatch.context() as patch:
            if ordering:
                patch.setattr(OrderBy, "as_postgresql", reverse_order, raising=False)
                assert (await shared.afirst()).name == "Cy"
                assert calls == ["order"]
            else:
                patch.setattr(Exact, "as_postgresql", rewrite, raising=False)
                assert (await by_name.aget()).name == "Bob"
                assert calls == ["lookup"]
        assert (await shared.afirst()).name == "Ada"
        assert (await by_name.aget()).name == "Ada"
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("replacement", ["factory", "class"])
def test_private_read_uses_live_compiler_after_warmup(on_loop, monkeypatch, replacement):
    parent = Author.objects.using(pg.ALIAS).filter(pk__gt=0).order_by("name")
    shared = Author.objects.using(pg.ALIAS)
    original = Query.get_compiler
    api = BoltAPI()

    def filtered(query, *args, **kwargs):
        query.add_q(Q(name="Bob"))
        return original(query, *args, **kwargs)

    class FilteredCompiler(pg_compiler.SQLCompiler):
        def as_sql(self, *args, **kwargs):
            self.query.add_q(Q(name="Bob"))
            return super().as_sql(*args, **kwargs)

    @api.get("/read")
    async def read():
        assert (await parent.afirst()).name == "Ada"
        with monkeypatch.context() as patch:
            if replacement == "factory":
                patch.setattr(Query, "get_compiler", filtered)
            else:
                patch.setattr(pg_compiler, "SQLCompiler", FilteredCompiler)
            assert (await parent.afirst()).name == "Bob"
            assert (await shared.afirst()).name == "Bob"
            assert (await Author.objects.using(pg.ALIAS).afirst()).name == "Bob"
        assert (await parent.afirst()).name == "Ada"
        return {"ok": True}

    check(api)


def test_private_clone_sql_and_parameter_types_match_django(on_loop):
    people = Author.objects.using(pg.ALIAS)
    posts = BlogPost.objects.using(pg.ALIAS)

    def selects():
        for order in [("pk",), ("-name", "id"), ()]:
            for predicate in ({"name": "A%_da"}, {"pk__lte": 99}, {"name__gt": "A"}, {"pk__gte": 0}):
                yield people.filter(**predicate).order_by(*order)[1:4]
        yield people.filter(pk=1).filter(pk=2).filter(pk=1)[:21]
        yield posts.filter(pk__lt=12).filter(author_id=1).order_by("-id")[:1]
        yield posts.filter(pk__gt=2).order_by("title").reverse()[5:7]
        yield posts.filter(title="Loops")[:1]
        yield people.filter(name__in=["Ada", "Bob", "Ada", None]).order_by("name")[:2]
        yield people.filter(pk__range=(3, 7), name__isnull=False)[:4]
        yield posts.filter(author_id__in=[1, 2], published=True)[:3]
        yield posts.filter(author_id__isnull=True, published=False)[:1]
        for pattern in ("iexact", "contains", "icontains", "startswith", "istartswith", "endswith", "iendswith"):
            yield people.filter(**{f"name__{pattern}": r"A%_\å"})[:1]

    expected = []
    for rows in selects():
        compiler = rows.query.get_compiler(using=pg.ALIAS)
        expected.append(compiler.as_sql())
    prepared = list(selects())
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for rows, (sql, params) in zip(prepared, expected, strict=True):
            compiler = rows.query.get_compiler(using=pg.ALIAS)
            snapshot = vars(compiler).copy()
            compiled = _orm_native.compile_select(rows, compiler.connection, "all", private=True)
            assert compiled is not None
            statement, values, names = compiled
            assert (statement, values) == (sql, params)
            assert tuple(map(type, values)) == tuple(map(type, params))
            assert names == tuple(field.attname for field in rows.model._meta.concrete_fields)
            assert vars(compiler) == snapshot
            assert rows._result_cache is None
        return {"ok": True}

    check(api)


def test_long_private_reads_preserve_every_filter_after_the_plan_limit(on_loop):
    shared = Author.objects.using(pg.ALIAS)
    for i in range(67):
        shared = shared.filter(pk__gt=-i)
    api = BoltAPI()

    @api.get("/read")
    async def read():
        assert (await shared.afirst()).name == "Ada"
        for size in range(60, 68):
            branch = shared.all()
            branch.query.where.children = branch.query.where.children[:size]
            assert (await branch.order_by("name").alast()).name == "Cy"
            assert (await branch.aget(name="Bob")).name == "Bob"
            assert await branch.filter(name="Missing").afirst() is None
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_each_terminal_observes_the_current_operands(on_loop, loop_selects):
    people = Author.objects.using(pg.ALIAS).filter(name__in=["Ada", "Bob"]).order_by("-name")
    condition = people.query.where.children[0]
    current = condition.rhs
    limited = people[1:2]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        # Warm the connection without compiling the shared queryset.
        await Author.objects.using(pg.ALIAS).aexists()
        with django_calls(Author) as calls:
            assert await people.acount() == 2
            assert await people.aexists()
            assert (await people.aearliest("name")).name == "Ada"
            assert (await people.alatest("name")).name == "Bob"
            assert (await limited.aget()).name == "Ada"
            assert await people.aaggregate(n=Count("id"), first=Min("name"), last=Max("name")) == {
                "n": 2,
                "first": "Ada",
                "last": "Bob",
            }
            current[:] = ["Cy", "Cy"]
            assert await people.acount() == 1
            assert (await people.aget(name="Cy")).name == "Cy"
            assert await people.aaggregate(last=Max("name")) == {"last": "Cy"}
            assert not await limited.aexists()
        assert not calls
        assert [alias for alias, _ in loop_selects] == [pg.ALIAS] * 11
        with pytest.raises(TypeError, match="Cannot filter"):
            await limited.aget(name="Cy")
        assert await limited.aaggregate(n=Count("id")) == {"n": 0}
        assert people.query.where.children[0] is condition and condition.rhs is current
        assert not people.query.is_sliced and people._result_cache is limited._result_cache is None
        return {"ok": True}

    check(api)


def test_changed_lookup_clone_can_replace_the_visible_rows(on_loop, monkeypatch):
    people = Author.objects.using(pg.ALIAS).filter(name="Ada").order_by("name")
    source = people.query.where.children[0]
    calls = []
    api = BoltAPI()

    def replace(self):
        calls.append(self)
        return Exact(self.lhs, "Bob" if self is source else "Cy")

    @api.get("/read")
    async def read():
        assert (await people.afirst()).name == "Ada"
        with monkeypatch.context() as patch:
            patch.setattr(Exact, "clone", replace, raising=False)
            assert (await people.afirst()).name == "Bob"
        assert len(calls) == 1 and calls[0] is source
        assert (await people.afirst()).name == "Ada"
        assert people._result_cache is None and source.rhs == "Ada"
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_filtered_slices_follow_djangos_ordering_rules(on_loop):
    def unordered():
        # One matching row gives an unambiguous result even without ORDER BY.
        return Author.objects.using(pg.ALIAS).filter(name="Bob").order_by()[:1]

    # Django 6.1 respects order_by() in first(). Older versions attempt to
    # impose primary-key ordering, which is invalid once a slice is taken.
    try:
        expected = unordered().first()
    except TypeError as exc:
        error = str(exc)
    else:
        error = None

    cleared = unordered()
    nested = Author.objects.using(pg.ALIAS).filter(pk__gt=0).order_by("name")[1:3][:1]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        if error is None:
            assert await cleared.afirst() == expected
        else:
            with pytest.raises(TypeError) as caught:
                await cleared.afirst()
            assert str(caught.value) == error
        assert (await nested.aget()).name == "Bob"
        assert await nested.aaggregate(n=Count("*"), name_of_last=Max("name")) == {"n": 1, "name_of_last": "Bob"}
        assert await nested[1:].aaggregate(n=Count("*")) == {"n": 0}
        with pytest.raises(TypeError, match="Cannot filter"):
            await nested.aget(name="Bob")
        assert (await nested.afirst()).name == "Bob"
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("kind", ["registered", "replaced", "fresh"])
def test_lookup_clone_selects_the_same_rows_as_django(on_loop, monkeypatch, kind):
    people = Author.objects.using(pg.ALIAS)
    names = {"Ada": "Bob", "Bob": "Cy", "Cy": "Ada"}

    def advance(self):
        return type(self)(self.lhs, names[self.rhs])

    class AdvancingExact(Exact):
        clone = advance

    if kind == "registered":
        with register_lookup(Author._meta.get_field("name"), AdvancingExact):
            source = people.filter(name="Ada")
    else:
        source = people.filter(name="Ada")
        monkeypatch.setattr(Exact, "clone", advance, raising=False)

    def read_sync(rows):
        return (
            rows.get(),
            rows.first(),
            rows.last(),
            rows.earliest("name"),
            rows.latest("name"),
        )

    expected = read_sync(source)
    api = BoltAPI()

    @api.get("/read")
    async def read():
        rows = people.filter(name="Ada") if kind == "fresh" else source
        assert (
            await rows.aget(),
            await rows.afirst(),
            await rows.alast(),
            await rows.aearliest("name"),
            await rows.alatest("name"),
        ) == expected
        assert source._result_cache is None
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("method", ["get", "first", "last", "earliest", "latest"])
def test_read_router_can_change_parent_after_private_clone(on_loop, loop_selects, method):
    # Django clones the WHERE node but shares its ordinary lookups. A router
    # replacing the parent's predicates has a different effect from editing one.
    def filtered():
        return Author.objects.db_manager(hints={"active": True}).filter(name="Bob").order_by("pk")

    args = ("pk",) if method in ("earliest", "latest") else ()
    routes = []

    class Router:
        def db_for_read(self, model, **hints):
            if model is Author and hints.get("active"):
                routes.append(model)
                if clear:
                    source.query.where.children.clear()
                else:
                    source.query.where.children[0].rhs = "Cy"
                return pg.ALIAS

    api = BoltAPI()

    @api.get("/read")
    async def read():
        result = await getattr(source, "a" + method)(*args)
        assert result.name == expected
        return {"ok": True}

    with override_settings(DATABASE_ROUTERS=[Router()]):
        for clear in (True, False):
            source = filtered()
            routes.clear()
            expected = getattr(source, method)(*args).name
            assert expected == ("Bob" if clear else "Cy")
            expected_routes = routes.copy()
            routes.clear()
            source = filtered()
            check(api)
            assert routes == expected_routes
        assert [alias for alias, _ in loop_selects] == [pg.ALIAS, pg.ALIAS]


@pytest.mark.parametrize("method", ["count", "exists", "aggregate"])
def test_declined_scalar_read_does_not_repeat_lookup_clone(on_loop, method):
    class AdvancingExact(Exact):
        def clone(self):
            return type(self)(self.lhs, next(names))

    people = Author.objects.using(pg.ALIAS)
    with register_lookup(Author._meta.get_field("name"), AdvancingExact):
        rows = people.filter(name="Ada")

    kwargs = {"name_of_first": Min("name")} if method == "aggregate" else {}
    names = iter(("Bob", "Missing"))
    expected = getattr(rows, method)(**kwargs)
    names = iter(("Bob", "Missing"))
    api = BoltAPI()

    @api.get("/read")
    async def read():
        assert await getattr(rows, f"a{method}")(**kwargs) == expected
        return {"ok": True}

    check(api)


def test_prebuilt_get_uses_current_lookups_for_each_new_filter(on_loop):
    people = Author.objects.using(pg.ALIAS).filter(pk__gt=0)
    named = people.filter(name="Ada")
    seen = []

    class Redirect(Exact):
        def as_sql(self, compiler, connection):
            seen.append(self.rhs)
            return '"name" = %s', ("Bob",)

    api = BoltAPI()

    @api.get("/read")
    async def read():
        assert (await people.aget(name="Ada")).name == "Ada"
        with register_lookup(Author._meta.get_field("name"), Redirect):
            assert (await people.aget(name="Ada")).name == "Bob"
            assert (await named.aget(pk__gt=0)).name == "Ada"
        assert seen == ["Ada"]
        assert (await people.aget(name="Ada")).name == "Ada"
        return {"ok": True}

    check(api)
