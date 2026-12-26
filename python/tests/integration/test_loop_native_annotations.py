"""Compare expression planning with Django on the same PostgreSQL tables."""

from __future__ import annotations

import hashlib
from decimal import Decimal

import pytest
from django.core.exceptions import FieldError
from django.db import connections, models
from django.db.models import Avg, Count, F, Max, Min, Q, Sum, Value
from django.db.models.functions import MD5
from django.db.models.lookups import Exact
from django.db.models.signals import post_init
from django.test.utils import register_lookup

from django_bolt import BoltAPI, _orm_native, _orm_rows

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check, django_calls
from .test_loop_native_aggregates import Metric, Sample, metrics, samples  # noqa: F401

on_loop = pg.on_loop
loop_selects = pg.loop_selects
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True),
]


def test_arithmetic_aliases_and_projections_are_native(on_loop, loop_selects):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            posts = pg._posts().filter(pk__gte=1)
            named = posts.annotate(next_id=F("pk") + 1).order_by("pk")
            assert [v async for v in named.values_list("next_id", flat=True)[:8]] == [2, 3, 4]
            assert [(post.title, post.next_id) async for post in named] == [("Loops", 2), ("Lanes", 3), ("Pools", 4)]
            boosted = named.alias(score=2 * F("next_id")).annotate(points=F("score") - F("id"))
            assert [v async for v in boosted.order_by("-score").values("points", "title")][0] == {
                "points": 5,
                "title": "Pools",
            }
            post = await boosted.aget(title="Lanes")
            assert post.points == 4 and post.next_id == 3 and not hasattr(post, "score")
            assert post._state.db == pg.ALIAS and not post._state.adding
            values = posts.order_by("pk").values("title", original=F("title"), marker=Value("x%y"))
            assert await values.afirst() == {"original": "Loops", "title": "Loops", "marker": "x%y"}
            chunks = named.values_list("next_id", "title", named=True).aiterator(chunk_size=2)
            assert [row.next_id async for row in chunks] == [2, 3, 4]
        assert not calls, calls
        assert len(loop_selects) >= 5
        return {"ok": True}

    check(api)


def grouped():
    return (
        pg._posts()
        .exclude(pk=42)
        .values("published")
        .annotate(Count("id"), low=Min("title"), high=Max("title"), mean=Avg("id"), n=Count("author_id", distinct=True))
        .order_by("-n", "published")
    )


def test_grouped_annotations_keep_group_keys_and_param_order(on_loop, loop_selects):
    expected = list(grouped())
    sql = pg._last_statement(on_loop, connections[pg.ALIAS].connection.info.backend_pid)
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            groups = grouped()
            rows = [row async for row in groups]
            assert rows == expected and list(rows[0]) == list(expected[0])
            assert all(type(row["mean"]) is float for row in rows)
            assert loop_selects == [(pg.ALIAS, sql.encode())]
            assert [row async for row in groups.values_list("n", "published")] == [(2, True), (1, False)]
            assert await groups.all().acount() == 2
            assert await groups.all().aexists()
            assert await groups.afirst() == expected[0]
            assert await groups.alast() == expected[-1]
            assert await groups.aget(published=False) == expected[1]
        assert not calls, calls
        return {"ok": True}

    check(api)


def filtered():
    return (
        pg._posts()
        .filter(pk__lte=5)
        .values("published")
        .annotate(matches=Count("pk", filter=Q(title__startswith="L")), n=Count("*"))
        .filter(n__gt=1)
        .order_by("published")
    )


def test_aggregate_filter_and_having_bind_in_sql_order(on_loop, loop_selects):
    expected = list(filtered())
    sql = pg._last_statement(on_loop, connections[pg.ALIAS].connection.info.backend_pid)
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            groups = filtered()
            assert [row async for row in groups] == expected == [{"published": True, "matches": 1, "n": 2}]
            assert loop_selects == [(pg.ALIAS, sql.encode())]
            assert await groups.all().aexists()
            assert not await groups.filter(matches__gt=1).aexists()
            assert await groups.all().acount() == 1
        assert not calls, calls
        return {"ok": True}

    check(api)


def amounts():
    return (
        Sample.objects.using(pg.ALIAS)
        .values("label")
        .annotate(mean=Avg("score"), total=Sum("units"), ids=Sum("id"), count=Count("score"))
        .order_by("label")
    )


@pytest.mark.usefixtures("samples")
def test_grouped_converters_and_nulls(on_loop):
    expected = list(amounts())
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            rows = [row async for row in amounts()]
            assert rows == expected
            assert all(type(row["total"]) is int and type(row["ids"]) is Decimal for row in rows)
            assert all(row["mean"] is None or type(row["mean"]) is float for row in rows)
            assert [row async for row in amounts().values_list("total", flat=True)] == [r["total"] for r in expected]
        assert not calls, calls
        return {"ok": True}

    check(api)


@pytest.mark.usefixtures("metrics")
def test_decimal_expressions_with_integer_powers_keep_the_output_type(on_loop):
    def amounts():
        adjusted = F("amount") + F("pk") ** 2
        return (
            Metric.objects.using(pg.ALIAS)
            .annotate(adjusted=adjusted, total=Sum(adjusted), n=Count(adjusted))
            .order_by("pk")
        )

    def typed(row):
        return tuple((type(value), value) for value in row)

    fields = ("adjusted", "total", "n")
    expected = [typed(row) for row in amounts().values_list(*fields)]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            assert [typed(row) async for row in amounts().values_list(*fields)] == expected
            assert [typed((obj.adjusted, obj.total, obj.n)) async for obj in amounts()] == expected
        assert not calls, calls
        return {"ok": True}

    check(api)


def test_float_expressions_convert_numeric_results(on_loop):
    # psycopg can bind a float as a numeric literal. PostgreSQL then returns a numeric.
    def rows():
        posts = pg._posts().filter(pk__gte=1).order_by("pk")
        return (
            posts.annotate(half=F("pk") / 2.5, more=F("pk") * 0.1).values_list("half", "more"),
            posts.values("pk").annotate(rate=Value(2.5)).values_list("rate", "pk"),
            posts.order_by().values("published").annotate(total=Sum(F("pk") * 2.5), low=Min(F("pk") / 2.5)),
        )

    expected = [list(query) for query in rows()]
    assert all(type(value) is float for value in expected[0][0])
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for query, result in zip(rows(), expected, strict=True):
            found = [row async for row in query]
            assert repr(found) == repr(result)
        return {"ok": True}

    check(api)


class Stock(models.Model):
    quantity = models.PositiveIntegerField(null=True)

    class Meta:
        app_label = "native_annotations"


def test_positive_integer_expressions_respect_django_lookup_bounds(on_loop):
    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Stock)
    stock = Stock.objects.db_manager(pg.ALIAS)
    stock.bulk_create([Stock(quantity=2), Stock()])

    def values():
        quantity = F("quantity")
        return stock.order_by("pk").annotate(doubled=quantity + quantity, delta=quantity - quantity)

    expected = list(values().filter(doubled__gte=-1).values_list("doubled", flat=True))
    api = BoltAPI()

    @api.get("/read")
    async def read():
        qs = values().filter(doubled__gte=-1)
        assert [v async for v in qs.values_list("doubled", flat=True)] == expected == [4, None]
        assert await qs.acount() == 2
        assert await qs.filter(quantity__isnull=True).aexists()
        with django_calls() as calls:
            assert await values().filter(delta__gte=-1).acount() == 1
            power = stock.annotate(power=F("quantity") ** F("quantity"))
            assert type((await power.aget(quantity=2)).power) is int
        assert not calls, calls
        return {"ok": True}

    check(api)


def test_unsupported_extensions_replay_private_snapshots(on_loop):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            target = F("pk")
            addend = Value(1)
            names = ["Loops", "Pools"]
            where = Q(title__in=names)
            base = pg._posts().annotate(next_id=target + addend).order_by("pk")
            groups = pg._posts().values("published").annotate(n=Count("pk", filter=where)).filter(n__gt=0)
            target.name = "missing"
            addend.value = 50
            names.clear()
            where.children.clear()
            assert [n async for n in base.values_list("next_id", flat=True)] == [2, 3, 4]
            assert await groups.aget(published=True) == {"published": True, "n": 2}
        assert not calls, calls
        # A Django-only expression resolves the original clone's inputs.
        lower = base.annotate(normalized=MD5("title"))
        assert [(p.next_id, p.normalized) async for p in lower] == [
            (2, md5("Loops")),
            (3, md5("Lanes")),
            (4, md5("Pools")),
        ]
        assert [r async for r in groups.order_by("published").distinct()] == [{"published": True, "n": 2}]
        assert [r async for r in groups.all()] == [{"published": True, "n": 2}]
        with pytest.raises(ValueError, match="conflicts"):
            base.annotate(title=F("pk"))
        with pytest.raises(FieldError, match="Cannot select"):
            base.alias(private=F("pk")).values("private")
        with pytest.raises(FieldError, match="Cannot resolve"):
            base.annotate(unknown=F("missing") + 1)
        with pytest.raises(TypeError, match="alias"):
            base.annotate(F("pk") + 1)
        with pytest.raises(TypeError, match="unordered"):
            await groups.afirst()
        with django_calls() as calls:
            assert (await base.aget(next_id=2)).title == "Loops"
        assert not calls, calls
        return {"ok": True}

    check(api)


def test_fallback_clones_share_scalar_annotations_but_keep_their_own_mapping(on_loop):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        source = pg._posts().annotate(step=F("id") + 1).order_by("pk")
        child = source.annotate(normalized=MD5("title"))
        assert [(p.step, p.normalized) async for p in child] == [
            (2, md5("Loops")),
            (3, md5("Lanes")),
            (4, md5("Pools")),
        ]
        # Query.clone() copies the mapping, retaining the expressions inside.
        shared = child.query.annotations.pop("step")
        with django_calls() as calls:
            assert (await source.aget(step=2)).title == "Loops"
        assert not calls, calls
        shared.rhs.value = 40
        assert (await source.aget(step=41)).title == "Loops"
        assert source.query.annotations["step"] is shared
        assert "normalized" not in source.query.annotations
        return {"ok": True}

    check(api)


def test_fallback_clone_keeps_fields_lazy_and_honors_late_converters(on_loop, monkeypatch):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        source = pg._posts().annotate(step=F("id") + 1).alias(lazy=Value("text"))

        def premature(*args, **kwargs):
            raise AssertionError("The unused alias must stay lazy")

        with monkeypatch.context() as patch:
            patch.setattr(models.CharField, "__init__", premature)
            child = source.annotate(normalized=MD5("title"))
        shared = child.query.annotations["step"]
        delta = 80
        shared.convert_value = lambda value, _expression, _connection: value + delta
        assert (await source.aget(step=2)).step == 82
        return {"ok": True}

    check(api)


def md5(text):
    return hashlib.md5(text.encode()).hexdigest()


def related_groups():
    return (
        pg.Author.objects.using(pg.ALIAS)
        .values("name")
        .annotate(
            num=Count("posts__pk", distinct=True),
            published=Count("posts__pk", filter=Q(posts__published=True), distinct=True),
            labels=Count("posts__tags__name", distinct=True),
        )
        .order_by("-num", "name")
    )


def test_joined_expression_columns_and_filtered_aggregates(on_loop, loop_selects):
    expected = list(related_groups())
    sql = pg._last_statement(on_loop, connections[pg.ALIAS].connection.info.backend_pid)
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            groups = related_groups()
            rows = [r async for r in groups]
            assert rows == expected
            assert rows[-1] == {"name": "Cy", "num": 0, "published": 0, "labels": 0}
            assert loop_selects == [(pg.ALIAS, sql.encode())]
            assert await groups.all().acount() == 3
            assert await groups.filter(num__gt=1).aexists()
            assert (await groups.aget(name="Ada"))["labels"] == 2
            authors = pg.Author.objects.using(pg.ALIAS).annotate(posts_count=Count("posts__id")).order_by("pk")
            assert [(r.name, r.posts_count) async for r in authors] == [("Ada", 2), ("Bob", 1), ("Cy", 0)]
            by_title = pg._posts().order_by("pk")
            titles = by_title.annotate(writer=F("author__name"), next_id=F("pk") + F("author__pk"))
            assert [row.writer async for row in titles] == ["Ada", "Ada", "Bob"]
            assert [row async for row in titles.values("writer", "next_id")][2] == {"writer": "Bob", "next_id": 5}
            assert (await titles.aget(writer="Bob")).title == "Pools"
            expanded = by_title.annotate(step=F("id") + 2).filter(author__name="Ada")
            assert [value async for value in expanded.values_list("author__name", "step")] == [("Ada", 3), ("Ada", 4)]
            chained = expanded.annotate(labels=Count("tags__pk"))
            assert [row async for row in chained.values("labels", "step")] == [
                {"labels": 2, "step": 3},
                {"labels": 1, "step": 4},
            ]
        assert not calls, calls
        return {"ok": True}

    check(api)


def related_models():
    return pg._posts().select_related("author").annotate(labels=Count("tags")).order_by("id")


def test_select_related_annotations_keep_relation_caches(on_loop, loop_selects):
    expected = [(row.title, row.labels, row.author.name) for row in related_models()]
    sql = pg._last_statement(on_loop, connections[pg.ALIAS].connection.info.backend_pid)
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            posts = related_models()
            assert [(row.title, row.labels, row.author.name) async for row in posts] == expected
            assert loop_selects == [(pg.ALIAS, sql.encode())]
            assert await posts.all().acount() == len(expected)
            assert (await posts.aget(labels=1)).author.name == "Ada"
            assert [x async for x in posts.values_list("labels", flat=True)] == [2, 1, 2]
            by_author = pg._posts().annotate(writer=F("author__name")).select_related("author").order_by("pk")
            assert [row.author.name == row.writer async for row in by_author] == [True, True, True]
            assert not (await by_author.select_related(None).afirst())._state.fields_cache
            prefixed = pg.Author.objects.using(pg.ALIAS).annotate(Count("posts")).order_by("pk")
            assert [row.posts__count async for row in prefixed] == [2, 1, 0]
        assert not calls, calls
        return {"ok": True}

    check(api)


def test_relation_ordering_on_annotations_uses_django_column_order(on_loop):
    def queries():
        authors = pg.Author.objects.using(pg.ALIAS)
        posts = pg._posts()
        return (
            authors.annotate(c=Count("posts")).order_by("posts"),
            authors.values("name").annotate(c=Count("posts")).order_by("-posts", "name"),
            posts.order_by("-author").values("author__name").annotate(num=Count("tags")),
            posts.values("title", writer=F("author__name")).annotate(num=Count("tags")).order_by("writer"),
            posts.annotate(writer=F("author__name")).order_by("-writer").values("title", "writer"),
            posts.filter(tags__name="rust").annotate(n=Count("tags")).order_by("title"),
        )

    expected = [qs.query.get_compiler(using=pg.ALIAS).as_sql() for qs in queries()]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            for qs, statement in zip(queries(), expected, strict=True):
                compiled = _orm_native.compile_select(qs, connections[pg.ALIAS], "all")
                assert compiled is not None, statement
                assert compiled[:2] == statement
                assert list(map(type, compiled[1])) == list(map(type, statement[1]))
        assert not calls, calls
        return {"ok": True}

    check(api)


def test_grouped_count_keeps_related_ordering_only_when_django_does(on_loop):
    def queries():
        authors = pg.Author.objects.using(pg.ALIAS).annotate(n=Count("posts")).order_by("posts__title")
        return authors, authors.values("pk"), authors[1:], authors.values("pk")[1:]

    expected = [(qs.count(), qs.exists()) for qs in queries()]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            assert [(await qs.acount(), await qs.aexists()) for qs in queries()] == expected
        assert not calls, calls
        return {"ok": True}

    check(api)


def test_annotated_related_rows_recheck_late_signals(on_loop):
    post = related_models().first()

    def values(obj):
        return tuple(getattr(obj, f.attname) for f in obj._meta.concrete_fields)

    rows = [(*values(post), post.labels, *values(post.author))]
    seen = []

    def initialized(sender, instance, **kwargs):
        seen.append((sender, instance.pk, hasattr(instance, "labels")))

    api = BoltAPI()

    @api.get("/read")
    async def read():
        qs = related_models()
        compiled = _orm_native.compile_select(qs, connections[pg.ALIAS], "all")
        assert compiled is not None
        shape = compiled[2]
        post_init.connect(initialized, sender=pg.BlogPost)
        post_init.connect(initialized, sender=pg.Author)
        try:
            assert _orm_rows.native_rows(qs, shape, rows, pg.ALIAS, defer_hooks=True) is None
            assert not seen
            result = _orm_rows.native_rows(qs, shape, rows, pg.ALIAS)[0]
            assert seen == [(pg.BlogPost, post.pk, False), (pg.Author, post.author.pk, False)]
            assert result.labels == post.labels and result.author == post.author
        finally:
            post_init.disconnect(initialized, sender=pg.Author)
            post_init.disconnect(initialized, sender=pg.BlogPost)
        return {"ok": True}

    check(api)


def test_filter_after_many_aggregate_keeps_two_join_scopes(on_loop):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        authors = pg.Author.objects.using(pg.ALIAS).order_by("name")
        counts = authors.annotate(num=Count("posts"))
        published = counts.filter(posts__published=True)
        assert [(row.name, row.num) async for row in published] == [("Ada", 2), ("Bob", 1)]
        with django_calls() as calls:
            limited = authors.filter(posts__published=True).annotate(num=Count("posts"))
            assert [(row.name, row.num) async for row in limited] == [("Ada", 1), ("Bob", 1)]
            assert [row.num async for row in counts] == [2, 1, 0]
        assert not calls, calls
        return {"ok": True}

    check(api)


def test_column_comparisons_keep_binding_and_join_order(on_loop):
    def queries():
        posts = pg._posts().order_by("pk")
        authors = pg.Author.objects.using(pg.ALIAS).order_by("name")
        return (
            posts.filter(title=F("title")),
            posts.filter(pk__lte=F("author_id") + 1).filter(published=True),
            posts.filter(pk__gt=1).filter(title=F("author__name")).filter(pk__lte=9),
            posts.filter(author__name=F("title")),
            posts.annotate(nxt=F("pk") + 1).filter(nxt=F("id") + 1).values("nxt"),
            posts.annotate(left=F("id") * 2, right=F("pk") + 1).filter(left=F("right")),
            posts.filter(pk__gte=F("id")).filter(pk__lt=F("pk") + 1).filter(pk__in=[1, 2]),
            authors.filter(pk=F("posts__id")).values_list("name", flat=True),
        )

    expected = [qs.query.get_compiler(using=pg.ALIAS).as_sql() for qs in queries()]
    results = [list(qs) for qs in queries()]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            for qs, statement, result in zip(queries(), expected, results, strict=True):
                compiled = _orm_native.compile_select(qs, connections[pg.ALIAS], "all")
                assert compiled is not None, statement
                assert compiled[:2] == statement
                assert list(map(type, compiled[1])) == list(map(type, statement[1]))
                assert [x async for x in qs] == result
            posts = pg._posts().order_by("pk")
            assert (await posts.aget(pk=F("id"), title="Lanes")).pk == 2
            assert await posts.filter(pk=F("pk") + 1).acount() == 0
            assert await posts.filter(pk__lte=F("id")).aexists()
            rhs = F("author_id") + 1
            filtered = posts.filter(pk=rhs)
            rhs.lhs.name = "missing"
            rhs.rhs.value = 99
            assert [p.title async for p in filtered] == ["Lanes", "Pools"]
        assert not calls, calls
        # A later unsupported operation must reconstruct the old tree.
        assert [p.title async for p in filtered.distinct()] == ["Lanes", "Pools"]
        return {"ok": True}

    check(api)


def test_expression_comparisons_preserve_filter_time_lookups_and_alias_scopes(on_loop):
    class Rewrite(Exact):
        def get_prep_lookup(self):
            self.rhs = "Bob"
            return super().get_prep_lookup()

    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            posts = pg._posts().order_by("pk").values_list("title", flat=True)
            field = posts.filter(author__name=F("author__name"))
            alias = posts.annotate(writer=F("author__name")).filter(writer=F("author__name"))
            authors = pg.Author.objects.using(pg.ALIAS).filter(posts__id=F("pk"))
        assert not calls, calls
        with register_lookup(pg.Author._meta.get_field("name"), Rewrite):
            assert [title async for title in field] == ["Loops", "Lanes", "Pools"]
            assert [row[0] async for row in alias.values_list("title")] == ["Loops", "Lanes", "Pools"]
            fresh = posts.filter(author__name=F("author__name"))
            assert [title async for title in fresh] == ["Pools"]
        # The second filter must use another post by the same author.
        assert [a.name async for a in authors.filter(posts__published=False)] == ["Ada"]
        return {"ok": True}

    check(api)
