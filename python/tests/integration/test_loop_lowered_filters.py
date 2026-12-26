"""Filters compile natively before and after Django resolves them, with the SQL and the rows of Django."""

from __future__ import annotations

import datetime as dt
import re
from decimal import Decimal
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
from django.core.exceptions import FieldDoesNotExist, FieldError
from django.db import connections, models
from django.db.models import Case, Count, Exists, F, OrderBy, OuterRef, Q, Value, When
from django.db.models.expressions import CombinedExpression
from django.db.models.fields import DateTimeField
from django.db.models.functions import Coalesce, ExtractMonth, ExtractYear, Length, Lower, Random, TruncDate
from django.db.models.lookups import Exact, GreaterThan, IntegerFieldExact, LessThanOrEqual, Regex, YearExact
from django.db.models.sql.query import Query
from django.db.models.sql.where import WhereNode
from django.test.utils import register_lookup
from django.utils import timezone

from django_bolt import BoltAPI, _orm_native
from tests.test_models import Author, BlogPost, Tag

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check
from .test_loop_private_lowering import TERMINALS, check_sql, compile_rows, django_sql

pytestmark = pytest.mark.postgres
on_loop = pg.on_loop
loop_selects = pg.loop_selects
UTC = dt.UTC
BERLIN = ZoneInfo("Europe/Berlin")
MOMENT = dt.datetime(2024, 3, 1, 12, 30, 5, 123, tzinfo=UTC)
# Berlin has no such local time.
GAP = dt.datetime(2024, 3, 31, 2, 30, tzinfo=BERLIN)
DAY = dt.date(2024, 2, 29)
CLOCK = dt.time(3, 4, 5)
SPAN = dt.timedelta(days=1, seconds=3)
KEY = UUID(int=77)


class Event(models.Model):
    made = models.DateTimeField()
    at = models.DateTimeField(null=True)
    day = models.DateField(null=True)
    clock = models.TimeField(null=True)
    span = models.DurationField(null=True)
    amount = models.DecimalField(max_digits=8, decimal_places=2, null=True)
    key = models.UUIDField()
    name = models.CharField(max_length=20, null=True)
    rank = models.IntegerField(null=True)
    hits = models.IntegerField(default=0)
    author = models.ForeignKey(Author, models.CASCADE, null=True, related_name="+")

    class Meta:
        app_label = "lowered_filters"
        db_table = "lowered_event"


def events():
    return Event.objects.using(pg.ALIAS)


def authors():
    return Author.objects.using(pg.ALIAS)


def posts():
    return BlogPost.objects.using(pg.ALIAS)


def tags():
    return Tag.objects.using(pg.ALIAS)


@pytest.fixture
def rows(on_loop):
    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Event)
    ada = authors().get(name="Ada")
    empty = {"at": None, "day": None, "clock": None, "span": None, "amount": None, "author": None}
    events().bulk_create(
        [
            Event(made=MOMENT, at=MOMENT, day=DAY, clock=CLOCK, span=SPAN, amount=Decimal("1.50"), key=KEY, rank=1),
            Event(made=MOMENT, at=GAP, day=DAY, clock=CLOCK, amount=2, key=KEY, name="abc", rank=1, hits=1, author=ada),
            Event(
                made=dt.datetime(2023, 12, 31, 23, 30, tzinfo=UTC),
                at=dt.datetime(2023, 12, 31, 23, 30, tzinfo=UTC),
                day=dt.date(2020, 12, 31),
                clock=dt.time(23, 59, 59, 999999),
                span=dt.timedelta(microseconds=-1),
                amount=Decimal("-3.00"),
                key=UUID(int=1),
                name="Abd",
                rank=5,
                hits=4,
            ),
            Event(made=GAP, key=KEY, name="a.c", rank=None, hits=1, **empty),
        ]
    )


def comparisons():
    earlier = MOMENT - SPAN
    return {
        "datetime": events().filter(at__gt=earlier),
        "datetimes": events().filter(at__gte=earlier, made__lt=GAP),
        "zone": events().filter(at__lt=GAP),
        "same zone": events().filter(at=GAP),
        "range": events().filter(made__range=(earlier, GAP)),
        "in": events().filter(made__in=[MOMENT, MOMENT, GAP]),
        "date": events().filter(day=DAY),
        "dates": events().filter(day__range=(DAY, DAY)),
        "date and null": events().filter(day__in=[DAY, None]),
        "time": events().filter(clock__lte=CLOCK),
        "duration": events().filter(span__gt=dt.timedelta(0)),
        "decimal": events().filter(amount__gte=Decimal("1.5")),
        "decimal in": events().filter(amount__in=[Decimal("1.5"), Decimal("1.50"), 2]),
        "uuid": events().filter(key=KEY),
        "uuid in": events().filter(key__in=[KEY, UUID(int=1)]),
        "not null column": events().exclude(made__gt=MOMENT),
        "nullable column": events().exclude(at__gt=MOMENT),
        "nullable columns": events().exclude(at__gt=earlier, name="abc"),
        "excluded or": events().exclude(Q(at__gt=MOMENT) | Q(name="abc")),
        "excluded in": events().exclude(name__in=["abc", "x"]),
        "not or": events().filter(~Q(at__gt=MOMENT) | Q(rank=1)),
        "excluded null": events().exclude(name="abc", name__isnull=False),
        "joined": events().filter(author__created_at__gt=earlier),
        "excluded join": events().exclude(author__name="Ada"),
        "excluded join and column": events().exclude(author__name="Ada", rank=1),
        "ordered": events().filter(at__gt=earlier).order_by("-at")[:3],
        "values": events().filter(at__gt=earlier).values("day", "at"),
        "case": events().annotate(x=Case(When(at__gt=earlier, then=Value(1)), default=Value(0))),
        "annotation": events().annotate(x=F("at")).filter(x__gt=earlier),
        "exists": authors().filter(Exists(events().filter(author=OuterRef("pk"), at__gt=earlier))),
    }


def parts():
    return {
        "date": events().filter(at__date=DAY),
        "date later": events().filter(at__date__gt=DAY),
        "date range": events().filter(at__date__range=(DAY, GAP.date())),
        "date in": events().filter(at__date__in=[MOMENT.date()]),
        "date null": events().filter(at__date__isnull=True),
        "time": events().filter(at__time__gt=CLOCK),
        "month": events().filter(at__month=3),
        "month in": events().filter(at__month__in=[1, 3]),
        "month later": events().filter(day__month__gte=2),
        "day": events().filter(day__day=29),
        "quarter": events().filter(at__quarter=1),
        "week": events().filter(at__week=9),
        "week day": events().filter(at__week_day=6),
        "iso week day": events().filter(at__iso_week_day=5),
        "hour": events().filter(at__hour=12),
        "hour of a time": events().filter(clock__hour=3),
        "minute": events().filter(at__minute=30),
        "second": events().filter(at__second__gt=2),
        "month of the date": events().filter(at__date__month=3),
        "excluded date": events().exclude(at__date=DAY),
        "excluded month": events().exclude(made__month=3),
        "joined": events().filter(author__created_at__date__gt=DAY),
        "or": events().filter(Q(at__month=3) | Q(at__date=DAY)),
        "case": events().annotate(x=Case(When(at__date=DAY, then=Value(1)), default=Value(0))),
    }


def arithmetic():
    return {
        "column": events().filter(rank=F("hits") + 1),
        "columns": events().filter(rank__lt=F("hits") * 2 + F("rank")),
        "excluded": events().exclude(rank=F("hits") + 1),
        "excluded nullable": events().exclude(hits=F("rank") + 1),
        "excluded column": events().exclude(hits=F("rank")),
        "or": events().filter(Q(rank=F("hits") + 1) | Q(rank=1)),
        "decimal": events().filter(amount__gt=F("amount") * 2),
        "joined": events().filter(rank=F("author__id") + 1),
        "annotation": events().annotate(x=F("rank") + 1).filter(hits=F("x")),
    }


def xor():
    one, two, three = Q(rank=1), Q(hits=1), Q(name="abc")
    everything, nothing = ~Q(pk__in=[]), Q(pk__in=[])
    return {
        "two": events().filter(one ^ two),
        "three": events().filter(one ^ two ^ three),
        "five": events().filter(one ^ two ^ three ^ Q(pk=1) ^ Q(pk=2)),
        "excluded": events().exclude(one ^ three),
        "not": events().filter(~(one ^ two)),
        "not inside": events().filter(~one ^ three),
        "groups": events().filter((one & three) ^ (two | three)),
        "or outside": events().filter((one ^ two) | three),
        "and outside": events().filter(one ^ two, pk__gt=1),
        "always false": events().filter(nothing ^ two),
        "always true": events().filter(everything ^ two),
        "only true": events().filter(everything ^ everything),
        "only false": events().filter(nothing ^ nothing),
        "one true of three": events().filter(one ^ everything ^ two),
        "joined": events().filter(Q(author__name="Ada") ^ two),
        "column": events().filter(Q(rank=F("hits")) ^ two),
        "case": events().annotate(x=Case(When(one ^ two, then=Value(1)), default=Value(0))),
        "case filter": events().annotate(x=Case(When(one ^ three, then=Value(1)), default=Value(0))).filter(x=1),
    }


def lookups():
    return {
        "columns": events().annotate(x=GreaterThan(F("rank"), F("hits"))),
        "value": events().annotate(x=GreaterThan(F("rank"), 1)),
        "values": events().annotate(x=Exact(F("rank"), F("hits"))).values("x"),
        "filter": events().annotate(x=GreaterThan(F("rank"), F("hits"))).filter(x=True),
        "order": events().annotate(x=GreaterThan(F("rank"), F("hits"))).order_by("x"),
        "joined": events().annotate(x=GreaterThan(F("rank"), F("author__id"))),
        "alias": events().alias(x=LessThanOrEqual(F("rank"), F("hits"))).filter(x=False),
    }


def many():
    return {
        "column": posts().filter(tags__name="rust"),
        "key": posts().filter(tags=2),
        "pk": posts().filter(tags__pk=2),
        "keys": posts().filter(tags__in=[1, 2]),
        "columns": posts().filter(tags__name="rust", tags__id__gt=1),
        "or": posts().filter(Q(tags__name="rust") | Q(published=True)),
        "null": posts().filter(tags__isnull=True),
        "not null": posts().filter(tags__isnull=False),
        "distinct": posts().filter(tags__name="rust").distinct(),
        "ordered": posts().filter(tags__name="rust").order_by("title"),
        "ordered by the relation": posts().filter(tags__name="rust").order_by("tags__name"),
        "values": posts().filter(tags__name="rust").values("title", "tags__name"),
        "reverse": tags().filter(posts__title="Loops"),
        "deep": authors().filter(posts__tags__name="rust"),
        "parent": posts().filter(tags__name="rust").select_related("author"),
    }


def excluded():
    return {
        "column": posts().exclude(tags__name="rust"),
        "key": posts().exclude(tags=2),
        "pk": posts().exclude(tags__pk=2),
        "in": posts().exclude(tags__name__in=["rust", "x"]),
        "null": posts().exclude(tags__isnull=True),
        "not null": posts().exclude(tags__isnull=False),
        "twice": posts().exclude(tags__name="rust").exclude(tags__name="x"),
        "after a filter": posts().filter(published=True).exclude(tags__name="rust"),
        "after the same relation": posts().filter(tags__name="rust").exclude(tags__name="x"),
        "not": posts().filter(~Q(tags__name="rust") | Q(title="Loops")),
        "two conditions": posts().exclude(tags__name="rust", title="Loops"),
        "or": posts().exclude(Q(tags__name="rust") | Q(tags__name="x")),
        "reverse key": authors().exclude(posts__title="Loops"),
        "reverse null": authors().exclude(posts__isnull=True),
        "reverse": tags().exclude(posts__title="Loops"),
        "deep": authors().exclude(posts__tags__name="rust"),
        "other path": posts().exclude(author__posts__title="Loops"),
        "date": tags().exclude(posts__created_at__gt=MOMENT),
        "ordered": posts().exclude(tags__name="rust").order_by("title")[:3],
        "values": posts().exclude(tags__name="rust").values("title"),
        "parent": posts().exclude(tags__name="rust").select_related("author"),
    }


def years():
    return {
        "year": events().filter(at__year=2024),
        "year later": events().filter(at__year__gt=2023),
        "year from": events().filter(at__year__gte=2024),
        "year before": events().filter(at__year__lt=2024),
        "year until": events().filter(at__year__lte=2023),
        "year in": events().filter(at__year__in=[2023, 2024]),
        "year range": events().filter(at__year__range=(2023, 2024)),
        "year null": events().filter(at__year__isnull=True),
        "year of a date": events().filter(day__year=2024),
        "years of a date": events().filter(day__year__gte=2024, day__year__lt=2030),
        "iso year": events().filter(at__iso_year=2024),
        "iso year later": events().filter(at__iso_year__gt=2023),
        "iso year of a date": events().filter(day__iso_year=2020),
        "iso year in": events().filter(day__iso_year__in=[2020, 2024]),
        "year of the date": events().filter(at__date__year=2024),
        "years of the date": events().filter(at__date__year__lte=2024),
        "excluded": events().exclude(at__year=2024),
        "excluded later": events().exclude(made__year__gt=2023),
        "joined": events().filter(author__created_at__year__gt=2000),
        "or": events().filter(Q(at__year=2023) | Q(day__year=2024)),
        "case": events().annotate(x=Case(When(at__year=2024, then=Value(1)), default=Value(0))),
        "exists": authors().filter(Exists(events().filter(author=OuterRef("pk"), at__year=2024))),
        "first year": events().filter(at__year__gte=2),
        "last year": events().filter(at__year__lte=9998),
    }


def patterns():
    return {
        "regex": events().filter(name__regex=r"^a.c$"),
        "iregex": events().filter(name__iregex=r"^AB"),
        "escape": events().filter(name__regex=r"a\.c"),
        "percent": events().filter(name__regex="a%s|%"),
        "excluded": events().exclude(name__regex="^a"),
        "excluded text": posts().exclude(title__iregex="^LOOPS"),
        "joined": events().filter(author__name__regex="^A"),
        "case": events().annotate(x=Case(When(name__iregex="^A", then=Value(1)), default=Value(0))),
        "annotation": events().annotate(x=F("name")).filter(x__regex="^a"),
        "or": events().filter(Q(name__regex="^a") | Q(rank=5)),
    }


def conditions():
    """Comparisons that a filter has in place of a keyword."""
    return {
        "function": events().filter(Exact(Lower("name"), "abc")),
        "function and column": events().filter(GreaterThan(Lower("name"), Value("a")), rank=1),
        "excluded": events().exclude(Exact(Lower("name"), "abc")),
        "not": events().filter(~Q(Exact(Lower("name"), "abc"))),
        "or": events().filter(Q(Exact(Lower("name"), "abc")) | Q(rank=5)),
        "xor": events().filter(Q(GreaterThan(F("rank"), 1)) ^ Q(hits=1)),
        "columns": events().filter(GreaterThan(F("rank"), F("hits"))),
        "number": events().filter(GreaterThan(F("rank"), 1)),
        "length": events().filter(LessThanOrEqual(Length("name"), 3)),
        "arithmetic": events().filter(GreaterThan(F("rank") + 1, F("hits") * 2)),
        "coalesce": events().filter(Exact(Coalesce(F("name"), Value("x")), "x")),
        "datetimes": events().filter(LessThanOrEqual(F("at"), F("made"))),
        "joined": events().filter(Exact(F("author__name"), "Ada")),
        "joined twice": events().filter(Exact(F("author__name"), "Ada")).filter(author__name="Ada"),
        "joined before": events().filter(author__name="Ada").filter(Exact(F("author__name"), "Ada")),
        "excluded join": events().exclude(Exact(F("author__name"), "Ada")),
        "annotation": events().annotate(s=F("rank") + 1).filter(GreaterThan(F("s"), F("hits"))),
        "ordered": events().filter(GreaterThan(F("rank"), F("hits"))).order_by("-id")[:2],
        "selected": events().annotate(x=Exact(Lower("name"), "abc")),
        "selected length": events().annotate(x=GreaterThan(Length("name"), 2)).order_by("x"),
        "selected arithmetic": events().annotate(x=GreaterThan(F("rank") + 1, F("hits"))).filter(x=True),
    }


def selected():
    """Conditions that Django selects as a boolean."""
    return {
        "column": events().annotate(x=Q(rank=1)),
        "columns": events().annotate(x=Q(rank=1, hits=1)),
        "or": events().annotate(x=Q(rank=1) | Q(name="abc")),
        "xor": events().annotate(x=Q(rank=1) ^ Q(hits=1)),
        "not": events().annotate(x=~Q(rank=1)),
        "joined": events().annotate(x=Q(author__name="Ada")),
        "year": events().annotate(x=Q(at__year=2024)),
        "filter": events().annotate(x=Q(rank=1)).filter(x=True),
        "filter columns": events().annotate(x=Q(rank=1, hits=1)).filter(x=False),
        "filter not": events().annotate(x=~Q(hits=1)).filter(x=True),
        "alias": events().alias(x=Q(rank=1) | Q(hits=4)).filter(x=True),
        "order": events().annotate(x=Q(hits=1)).order_by("x", "id"),
        "hidden order": events().alias(x=Q(hits=1)).order_by("-x", "id"),
        "values": events().annotate(x=Q(rank=1)).values("id", "x"),
    }


def ordered():
    """Each query has one possible order of its rows."""
    unnamed = Case(When(name=None, then=Value(1)), default=Value(0))
    return {
        "nulls last": events().order_by(F("rank").desc(nulls_last=True), "id"),
        "nulls first": events().order_by(F("rank").asc(nulls_first=True), "-id"),
        "reversed nulls": events().order_by(F("rank").desc(nulls_last=True), F("name").asc(nulls_first=True)).reverse(),
        "bare column": events().order_by(F("rank"), "id"),
        "function": events().order_by(Lower("name"), "id"),
        "function descending": events().order_by(Lower("name").desc(nulls_last=True), "id"),
        "reversed function": events().order_by(Lower("name").desc(), "id").reverse(),
        "text": events().order_by(Length("name"), Lower("name"), "id")[:3],
        "arithmetic": events().order_by((F("rank") + F("hits") * 2).desc(nulls_last=True), "id"),
        "fallback": events().order_by(Coalesce("name", Value("")), "id"),
        "condition": events().order_by(unnamed, "-id"),
        "filtered": events().filter(at__year=2024).order_by(Lower("name").desc(), "id"),
        "joined column": events().order_by(F("author__name").desc(nulls_last=True), "id"),
        "joined function": posts().order_by(Lower("author__name").desc(), "id"),
        "joined filter": posts().filter(author__name="Ada").order_by(Lower("author__name"), F("title").desc()),
        "joined row": posts().select_related("author").order_by(Lower("author__name"), "id"),
        "selected column": events().annotate(r=F("rank")).order_by(F("r").desc(nulls_last=True), "id"),
        "selected arithmetic": events().annotate(n=F("rank") + 1).order_by(F("n").asc(nulls_first=True), "id"),
        "other annotation": events().annotate(n=F("rank") + 1).order_by(Lower("name"), "id"),
        "values": events().order_by(Lower("name"), "id").values("name", "rank"),
        "flat": events().order_by(F("name").desc(nulls_first=True), "id").values_list("name", flat=True),
        "slice": events().order_by(F("rank").desc(nulls_last=True), "id")[1:3],
    }


def loaded():
    """only() and defer() with annotations and with select_related()."""
    joined = posts().select_related("author")
    return {
        "expression": events().only("name").annotate(n=F("rank") + 1),
        "expression first": events().annotate(n=F("rank") + 1).only("name"),
        "deferred": events().defer("name", "at").annotate(l=Lower("name")),
        "joined column": events().only("name").annotate(a=F("author__name")),
        "condition": events().only("name").annotate(x=Q(rank=1)),
        "comparison": events().only("name").filter(rank=F("hits") + 1),
        "annotation filter": events().only("name").annotate(n=F("rank") + 1).filter(n__gt=1).order_by("n", "id"),
        "alias": events().only("name").alias(n=F("rank") + 1).filter(n=2),
        "joined filter": posts().only("title").filter(author__name="Ada"),
        "ordering": events().only("name").order_by(Lower("name").desc(), "id"),
        "relation": joined.only("title", "author"),
        "relation key": joined.only("title", "author_id"),
        "relation column": joined.only("title", "author__name"),
        "deferred column": joined.defer("content"),
        "deferred relation column": joined.defer("content", "author__email", "author__bio"),
        "filtered relation": joined.only("title", "author__name").filter(author__email__contains="a", published=True),
        "ordered relation": joined.only("title", "author__name").order_by(F("author__name").desc(), "id")[:2],
    }


SHAPES = [
    comparisons,
    parts,
    years,
    patterns,
    arithmetic,
    xor,
    lookups,
    conditions,
    selected,
    many,
    excluded,
    ordered,
    loaded,
]
BINDINGS = [{}, {"server_side_binding": True, "prepare_threshold": 1}]


def plain(row):
    if hasattr(row, "_meta"):
        cached = {name: plain(value) for name, value in row._state.fields_cache.items() if value is not None}
        return repr(({k: v for k, v in vars(row).items() if k != "_state"}, row._state.db, cached))
    return repr(row)


def tree(node):
    return re.sub(" object at 0x[0-9a-f]+", "", repr(node))


def terminals_of(rows):
    return ("all", "count", "exists") if rows.query.is_sliced or rows.query.group_by else TERMINALS


@pytest.mark.parametrize("shapes", SHAPES)
@pytest.mark.parametrize("on_loop", BINDINGS, indirect=True)
def test_resolved_filter_sql(rows, shapes):
    for query in shapes().values():
        check_sql([query], terminals_of(query))


@pytest.mark.parametrize("shapes", SHAPES)
@pytest.mark.parametrize("on_loop", BINDINGS, indirect=True)
def test_fresh_filter_sql_and_replay(rows, shapes):
    queries = shapes()
    expected = {name: {t: django_sql(q.all(), t) for t in terminals_of(q)} for name, q in queries.items()}
    api = BoltAPI()

    @api.get("/read")
    async def read():
        fresh = shapes()
        for name, statements in expected.items():
            assert type(vars(fresh[name])["_query"]) is not Query, name
            for terminal, (sql, params) in statements.items():
                compiled = compile_rows(fresh[name], terminal)
                assert compiled is not None, (name, terminal)
                assert compiled[:2] == (sql, params), (name, terminal)
                assert [type(p) for p in compiled[1]] == [type(p) for p in params], (name, terminal)
        for name, query in queries.items():
            replayed, query = fresh[name].query, query.query
            if expected[name]["all"][0]:
                assert replayed.sql_with_params() == query.sql_with_params(), name
            assert tree(replayed.annotations) == tree(query.annotations), name
            assert tree(replayed.where) == tree(query.where), name
            assert replayed.alias_refcount == query.alias_refcount, name
            assert list(replayed.alias_map) == list(query.alias_map), name
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("shapes", SHAPES)
def test_public_iteration_leaves_the_state_of_django(rows, shapes):
    """The application keeps the Query of a QuerySet that it iterates."""

    def state(query):
        _ = query.annotation_select
        return sorted(vars(query)), query.alias_refcount, list(query.alias_map), tree(query.where)

    expected, prepared = shapes(), shapes()
    for query in expected.values():
        django_sql(query, "all")
    api = BoltAPI()

    @api.get("/read")
    async def read():
        connection = connections[pg.ALIAS]
        native = 0
        for name, query in prepared.items():
            if _orm_native.compile_select(query, connection, "all") is not None:
                native += 1
                assert state(query.query) == state(expected[name].query), name
        assert native > len(prepared) / 3
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("shapes", SHAPES)
def test_filter_rows(rows, loop_selects, shapes):
    prepared = shapes()
    expected = {
        name: ([plain(row) for row in query.all()], query.count(), query.exists()) for name, query in prepared.items()
    }
    assert sum(1 for found, *_ in expected.values() if found) > len(expected) / 2
    api = BoltAPI()

    @api.get("/read")
    async def read():
        fresh = shapes()
        for name, (found, size, exists) in expected.items():
            for query in (fresh[name], prepared[name]):
                # Without an ordering, PostgreSQL can choose any order.
                assert sorted([plain(row) async for row in query.all()]) == sorted(found), name
                assert await query.acount() == size, name
                assert await query.aexists() is exists, name
        assert loop_selects
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("shapes", SHAPES)
def test_a_filter_is_native_after_django_compiled_it(rows, shapes):
    for query in shapes().values():
        tables = len(query.query.alias_map) or 1
        # The first compile fills the caches of the lookups and their columns.
        for _ in range(2):
            django_sql(query, "all")
        # Django adds the joins of ORDER BY and of select_related() to the
        # Query. A read cannot tell them from the joins of a filter.
        if shapes not in (ordered, loaded) or len(query.query.alias_map) == tables:
            check_sql([query], ("all", "count"))


@pytest.mark.parametrize("use_tz", [True, False])
@pytest.mark.parametrize("zone", ["Europe/Berlin", "America/New_York", "Asia/Kathmandu"])
def test_date_parts_use_the_time_zone_of_the_read(rows, settings, use_tz, zone):
    settings.USE_TZ = use_tz
    queries = {**parts(), **{f"years: {name}": query for name, query in years().items()}}
    with timezone.override(zone):
        expected = {name: (django_sql(query.all(), "all"), query.count()) for name, query in queries.items()}
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with timezone.override(zone):
            fresh = {**parts(), **{f"years: {name}": query for name, query in years().items()}}
            for name, (statement, size) in expected.items():
                for query in (fresh[name], queries[name]):
                    assert compile_rows(query.all())[:2] == statement, name
                    assert await query.acount() == size, name
        return {"ok": True}

    check(api)


def test_a_naive_datetime_warns_and_uses_the_default_time_zone(rows):
    naive = dt.datetime(2024, 3, 1, 7)
    with pytest.warns(RuntimeWarning, match="received a naive datetime"):
        prepared = events().filter(at__gt=naive)
    expected = django_sql(prepared.all(), "all")
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with pytest.warns(RuntimeWarning, match="received a naive datetime"):
            fresh = events().filter(at__gt=naive)
            assert await fresh.acount() == 2
        for query in (prepared, fresh):
            assert compile_rows(query.all())[:2] == expected
        return {"ok": True}

    check(api)


def test_a_changed_filter_class_stays_with_django(rows, monkeypatch):
    month = events().filter(at__month=3)
    date = events().filter(at__date=DAY)
    number = events().filter(rank=1)
    moment = events().filter(at__gt=MOMENT)
    year = events().filter(at__year=2024)
    pattern = events().filter(name__regex="a")
    function = events().filter(Exact(Lower("name"), "abc"))
    condition = events().annotate(x=Q(rank=1))
    api = BoltAPI()

    class Own(DateTimeField):
        pass

    class Late(GreaterThan):
        pass

    def sql(*_args):
        return "7 = 7", []

    @api.get("/read")
    async def read():
        def native(query):
            return _orm_native.filtered_plan(query.all(), "all") is not None

        changes = [
            (month, ExtractMonth, "as_sql", sql),
            (month, ExtractMonth, "lookup_name", "day"),
            (month, ExtractMonth, "get_tzname", lambda *_: "Asia/Tokyo"),
            (date, TruncDate, "as_sql", sql),
            (number, IntegerFieldExact, "as_sql", sql),
            (moment, GreaterThan, "process_rhs", sql),
            (year, YearExact, "as_sql", sql),
            (year, YearExact, "year_lookup_bounds", sql),
            (year, ExtractYear, "as_sql", sql),
            (pattern, Regex, "as_sql", sql),
            (function, Exact, "as_sql", sql),
            (function, Lower, "as_sql", sql),
            (condition, IntegerFieldExact, "as_sql", sql),
            (condition, WhereNode, "as_sql", sql),
            (condition, WhereNode, "select_format", sql),
        ]
        for query, owner, name, value in changes:
            assert native(query), (owner, name)
            with monkeypatch.context() as patch:
                patch.setattr(owner, name, value, raising=False)
                assert not native(query), (owner, name)
            assert native(query), (owner, name)
        for changed in ("lhs", "rhs", "class", "attribute"):
            query = events().filter(at__gt=MOMENT)
            lookup = query.query.where.children[0]
            if changed == "lhs":
                lookup.lhs = lookup.lhs.copy()
                lookup.lhs.target = Own()
            elif changed == "rhs":
                lookup.rhs = type("Moment", (dt.datetime,), {})(2024, 1, 1, tzinfo=UTC)
            elif changed == "class":
                lookup.__class__ = Late
            else:
                lookup.as_sql = sql
            assert not native(query), changed
        with register_lookup(DateTimeField, Late, lookup_name="month"):
            assert compile_rows(events().filter(at__month=MOMENT)) is None
        assert native(month) and compile_rows(events().filter(at__month=3)) is not None
        return {"ok": True}

    check(api)


def test_an_excluded_relation_keeps_an_application_condition(rows):
    """A changed subquery of an exclude() belongs to Django."""

    def change(name):
        query = posts().exclude(tags__name="rust")
        exists = query.query.where.children[0].children[0].lhs
        inner = exists.query
        if name == "template":
            exists.template = "NOT EXISTS(%(subquery)s)"
        elif name == "select":
            inner.annotations = {"a": Value(2)}
        elif name == "limit":
            inner.set_limits(high=2)
        elif name == "distinct":
            inner.distinct = True
        elif name == "alias":
            inner.alias_map = dict(reversed(inner.alias_map.items()))
        else:
            inner.where.children.reverse()
        return query

    expected = {name: django_sql(change(name), "all") for name in ("limit", "distinct", "where")}
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for name in ("template", "select", "alias"):
            assert _orm_native.filtered_plan(change(name).all(), "all") is None, name
        for name in ("limit", "distinct", "where"):
            compiled = compile_rows(change(name).all())
            assert compiled is None or compiled[:2] == expected[name], name
        return {"ok": True}

    check(api)


def test_a_repeated_relation_joins_again(rows, loop_selects):
    """Two filter() calls on one relation make two joins. The reads agree with Django."""

    def shapes():
        twice = posts().filter(tags__name="rust").filter(tags__id__gt=0)
        return [twice, authors().filter(posts__published=True).filter(posts__title="Loops"), twice.order_by("id")]

    prepared = shapes()
    expected = [(sorted(map(plain, query.all())), str(query.query).count("JOIN")) for query in prepared]
    assert [joins for _, joins in expected] == [4, 2, 4] or [joins for _, joins in expected] == [3, 2, 3]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for query, again, (found, _) in zip(shapes(), prepared, expected, strict=True):
            assert sorted([plain(row) async for row in query]) == found
            assert sorted([plain(row) async for row in again.all()]) == found
        return {"ok": True}

    check(api)


def test_a_grouped_filter(rows):
    def shapes():
        return [
            events().filter(at__gt=MOMENT - SPAN).values("day").annotate(n=Count("id")),
            events().filter(rank=F("hits") + 1).values("rank").annotate(n=Count("id")),
            events().values("day").annotate(n=Count("id", filter=Q(rank=1) ^ Q(hits=1))),
        ]

    check_sql(shapes(), ("all", "count"))


def test_a_changed_class_after_a_fresh_filter(rows, monkeypatch):
    """The read checks the live classes again."""
    api = BoltAPI()

    def sql(*_args):
        return "7 = 7", []

    @api.get("/read")
    async def read():
        shapes = [
            (lambda: events().filter(Exact(Lower("name"), "abc")), Exact),
            (lambda: events().filter(Exact(Lower("name"), "abc")), Lower),
            (lambda: events().filter(at__year=2024), YearExact),
            (lambda: events().filter(name__regex="a"), Regex),
            (lambda: events().annotate(x=Q(rank=1)), IntegerFieldExact),
        ]
        for shape, owner in shapes:
            query = shape()
            assert compile_rows(query) is not None, owner
            with monkeypatch.context() as patch:
                patch.setattr(owner, "as_sql", sql)
                assert compile_rows(query) is None, owner
                assert compile_rows(shape()) is None, owner
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("name", ["year_lookup_bounds_for_datetime_field", "year_lookup_bounds_for_date_field"])
def test_changed_year_bounds_stay_with_django(rows, monkeypatch, name):
    query = events().filter(at__year=2024, day__year=2024)
    api = BoltAPI()

    @api.get("/read")
    async def read():
        ops = connections[pg.ALIAS].ops
        assert compile_rows(query.all()) is not None
        for owner in (ops, type(ops)):
            with monkeypatch.context() as patch:
                patch.setattr(owner, name, lambda *_args, **_kwargs: [MOMENT, MOMENT], raising=False)
                assert compile_rows(query.all()) is None
                assert compile_rows(events().filter(at__year=2024, day__year=2024)) is None
        return {"ok": True}

    check(api)


def test_a_year_without_bounds_stays_with_django(rows):
    """Django raises an error, or finds no row, for a year that a date cannot have."""

    def outcome(query):
        try:
            return query.count()
        except (OverflowError, ValueError) as error:
            return type(error), str(error)

    values = [0, 1, -5, 9999, 10000, None, 2024.0, True, "2024"]
    expected = [outcome(events().filter(at__year=value)) for value in values]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        found = []
        for value in values:
            try:
                found.append(await events().filter(at__year=value).acount())
            except (OverflowError, ValueError) as error:
                found.append((type(error), str(error)))
        assert found == expected
        return {"ok": True}

    check(api)


def test_a_union_uses_the_time_zone_and_the_years_of_its_operands(rows):
    def shapes():
        return [
            events().filter(at__year=2024).union(events().filter(rank=5)),
            events().filter(rank=5).union(events().filter(at__month=3), all=True),
            events().filter(at__month=3).union(events().filter(day__year=2020), events().filter(rank=1)),
        ]

    check_sql(shapes(), ("all", "count"))


def test_a_late_select_related_or_only(rows, loop_selects):
    """A fresh query of this shape is a Query of Django, which the read then lowers."""

    def shapes():
        return [
            posts().only("title", "author__name").select_related("author"),
            posts().defer("author__bio", "content").select_related("author"),
            posts().select_related("author").only("title", "author").only("author__email"),
        ]

    check_sql(shapes())
    expected = [sorted(plain(row) for row in query) for query in shapes()]
    prepared = shapes()
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for queries in (shapes(), prepared):
            for query, found in zip(queries, expected, strict=True):
                assert sorted([plain(row) async for row in query]) == found
        assert loop_selects
        return {"ok": True}

    check(api)


def test_rows_have_the_order_of_django(rows, loop_selects):
    prepared = ordered()
    expected = {name: [plain(row) for row in query.all()] for name, query in prepared.items()}
    ends = {name: (plain(q.first()), plain(q.last())) for name, q in prepared.items() if not q.query.is_sliced}
    api = BoltAPI()

    @api.get("/read")
    async def read():
        fresh = ordered()
        for queries in (fresh, prepared):
            for name, found in expected.items():
                assert [plain(row) async for row in queries[name].all()] == found, name
            for name, found in ends.items():
                assert (plain(await queries[name].afirst()), plain(await queries[name].alast())) == found, name
        assert loop_selects
        return {"ok": True}

    check(api)


def test_a_random_order(rows, loop_selects):
    def shapes():
        return [
            events().order_by("?"),
            events().order_by("?").reverse(),
            events().filter(rank=1).order_by("name", "?")[:2],
            events().order_by("?").values("name"),
        ]

    check_sql(shapes(), ("all", "count", "exists"))
    size = events().count()
    prepared = events().order_by("?")
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for query in (*shapes(), prepared):
            assert compile_rows(query) is not None
        for query in (events().order_by("?"), prepared):
            assert len({row.pk async for row in query}) == size
        assert loop_selects
        return {"ok": True}

    check(api)


def test_a_grouped_or_distinct_order(rows):
    """Django can add an order expression to the groups or to the distinct columns."""

    def shapes():
        counted = events().values("name").annotate(n=Count("id"))
        return [
            counted.order_by(Lower("name")),
            counted.order_by(F("n").desc(nulls_last=True), "name"),
            counted.order_by(F("rank").desc()),
            counted.order_by("?"),
            events().distinct().order_by(Lower("name")),
            events().distinct().order_by(F("rank").desc(nulls_last=True)),
            events().values("rank").distinct().order_by("?"),
            events().order_by(Lower("name")).union(events().filter(rank=1)),
            events().filter(pk__in=events().order_by(Lower("name")).values("pk")[:1]),
            events().annotate(n=Lower("name")).order_by(Lower("name")),
            events().order_by(Lower("name"), Lower("name")),
        ]

    expected = [{t: django_sql(q.all(), t) for t in ("all", "count", "exists")} for q in shapes()]
    prepared = shapes()
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for queries in (shapes(), prepared):
            for number, (query, statements) in enumerate(zip(queries, expected, strict=True)):
                for terminal, statement in statements.items():
                    if (compiled := compile_rows(query.all(), terminal)) is not None:
                        assert compiled[:2] == statement, (number, terminal)
        return {"ok": True}

    check(api)


def test_a_changed_order_stays_with_django(rows, monkeypatch):
    def sql(*_args, **_kwargs):
        return "7", []

    class Custom(Lower):
        pass

    shapes = [
        (lambda: events().order_by(F("rank").desc(nulls_last=True)), OrderBy),
        (lambda: events().order_by(Lower("name")), Lower),
        (lambda: events().order_by(F("rank") + 1), CombinedExpression),
        (lambda: events().order_by("?"), Random),
    ]
    prepared = [shape() for shape, _ in shapes]
    custom = events().order_by(Custom("name"))
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for (shape, owner), before in zip(shapes, prepared, strict=True):
            query = shape()
            assert compile_rows(query) is not None, owner
            assert compile_rows(before.all()) is not None, owner
            with monkeypatch.context() as patch:
                patch.setattr(owner, "as_sql", sql)
                for changed in (query, before.all(), shape()):
                    assert compile_rows(changed) is None, owner
        assert compile_rows(custom) is None
        assert compile_rows(events().order_by(Custom("name"))) is None
        return {"ok": True}

    check(api)


def test_a_read_uses_the_present_state_of_an_order_expression(rows):
    """order_by() keeps the object of the application. Django reads it when it compiles the query."""
    api = BoltAPI()

    @api.get("/read")
    async def read():
        key = F("rank").desc()
        query = events().order_by(key)
        first = compile_rows(query)
        assert first[0].endswith('"rank" DESC')
        key.nulls_last = True
        compiled = compile_rows(query)
        if compiled is not None:
            assert compiled[0].endswith('"rank" DESC NULLS LAST')
        assert str(query.query).endswith('"rank" DESC NULLS LAST')
        return {"ok": True}

    check(api)


def test_deferred_names_that_only_django_accepts(rows):
    """Django raises the error, or ignores the relation that a query does not select."""

    def shapes():
        joined = posts().select_related("author")
        return [
            events().only("missing"),
            events().only("missing").annotate(n=F("rank")),
            events().only("author__name"),
            events().annotate(n=F("rank")).only("n"),
            events().defer("missing").select_related("author"),
            joined.only("title"),
            joined.defer("author"),
            joined.only("author__missing"),
            joined.only("title", "author__posts"),
        ]

    def outcome(query, terminal):
        try:
            return django_sql(query.all(), terminal)
        except (FieldError, FieldDoesNotExist, TypeError) as error:
            return type(error), str(error)

    terminals = ("all", "count")
    expected = [{t: outcome(query, t) for t in terminals} for query in shapes()]
    prepared = shapes()
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for queries in (shapes(), prepared):
            for number, (query, results) in enumerate(zip(queries, expected, strict=True)):
                for terminal, result in results.items():
                    compiled = compile_rows(query.all(), terminal)
                    assert compiled is None or compiled[:2] == result, (number, terminal)
        return {"ok": True}

    check(api)
