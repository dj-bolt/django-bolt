"""Shapes that need several native features at once keep the SQL and the rows of Django."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import date, datetime

import django
import pytest
from django.conf import settings
from django.contrib.postgres.aggregates import ArrayAgg
from django.db import connections
from django.db.models import (
    Avg,
    BooleanField,
    Case,
    CharField,
    Count,
    Exists,
    ExpressionWrapper,
    F,
    FloatField,
    IntegerField,
    Max,
    Min,
    OuterRef,
    Q,
    StdDev,
    Subquery,
    Sum,
    Value,
    Variance,
    When,
    Window,
)
from django.db.models.functions import (
    Cast,
    Coalesce,
    Concat,
    ExtractDay,
    ExtractYear,
    FirstValue,
    Greatest,
    Lag,
    Length,
    Mod,
    Now,
    Rank,
    Round,
    RowNumber,
    Sqrt,
    TruncDate,
    TruncDay,
    TruncMonth,
    Upper,
)
from django.db.models.lookups import GreaterThan, LessThan
from django.test.utils import override_settings
from django.utils import timezone as active

from django_bolt import BoltAPI, _orm_native

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_lowered_funcs import TOKYO, is_plan, plain, shifts  # noqa: F401 - a fixture
from .test_loop_native import check
from .test_loop_private_lowering import check_sql, compile_rows, django_sql

if django.VERSION >= (6, 0):
    from django.db.models import StringAgg

    COMMA = Value(",")
else:
    from django.contrib.postgres.aggregates import StringAgg

    COMMA = ","

pytestmark = pytest.mark.postgres
on_loop = pg.on_loop
loop_selects = pg.loop_selects
MONTH, DAY = TruncMonth("start"), TruncDate("start")
NEXT = ExpressionWrapper(F("count") + 1, output_field=IntegerField())


def _moment(*parts):
    # Django compares an aware value itself if USE_TZ is off.
    return datetime(*parts, tzinfo=TOKYO if settings.USE_TZ else None)


def _by_site(rows):
    return rows.order_by().values("site")


def groups(rows):
    """Aggregates over functions, and functions over aggregates."""
    sites = _by_site(rows)
    return {
        "month of a row": sites.annotate(x=Max(MONTH)),
        "date of a row": sites.annotate(x=Min(DAY)),
        "duration": sites.annotate(x=Sum(F("end") - F("start")), y=Avg(F("end") - F("start"))),
        "distinct months": sites.annotate(x=Count(MONTH, distinct=True)),
        "wrapped operand": sites.annotate(x=Max(NEXT), y=Max(Concat("name", Value("x")))),
        "filter by year": sites.annotate(x=Sum("count", filter=Q(start__year=2024))),
        "filter by pattern": sites.annotate(x=Count("id", filter=Q(name__regex="^a") ^ Q(count=66))),
        "difference": sites.annotate(x=Max("end") - Min("start")),
        "day of the maximum": sites.annotate(x=ExtractDay(Max("start"))),
        "month of the maximum": sites.annotate(x=TruncMonth(Max("start"))),
        "date of the maximum": sites.annotate(x=TruncDate(Max("start"))),
        "text": sites.annotate(x=Concat(Max("name"), Value("-"), Min("name")), y=Length(Max("name"))),
        "numbers": sites.annotate(x=Round(Avg("ratio"), 2), y=Sqrt(Sum("count")), z=Mod(Sum("count"), Value(3))),
        "cast": sites.annotate(x=Cast(Sum("count"), CharField(max_length=3)), y=Greatest(Max("count"), Min("count"))),
        "wrapped aggregate": sites.annotate(x=ExpressionWrapper(Sum("count") * 1.5, output_field=FloatField())),
        "case with a pattern": sites.annotate(x=Case(When(name__regex="^a", then=Sum("count")), default=Value(0))),
        "case with an alias": sites.annotate(n=Count("id")).annotate(
            x=Case(When(n__gt=1, then=Value("many")), default=Value("few"))
        ),
        "having relation": sites.annotate(n=Count("id")).filter(Q(n=2) | Q(site=1)),
        "having column": sites.annotate(n=Count("id")).filter(Q(n=2) ^ Q(site_id=1)),
        "having pattern": sites.annotate(n=Count("id")).filter(Q(n=2) | Q(name__regex="a")),
        "having arithmetic": sites.annotate(n=Count("id")).filter(n__gt=F("site") + 1),
        "having month": sites.annotate(x=Max(MONTH)).filter(x__gt=_moment(2024, 1, 1)),
        "having day": sites.annotate(x=ExtractDay(Max("start"))).filter(x__gt=5),
        "having date": sites.annotate(x=TruncDate(Max("start"))).filter(x__gt=date(2024, 1, 1)),
        "order by a day": sites.annotate(x=ExtractDay(Max("start"))).order_by("-x"),
        "month key": rows.order_by()
        .annotate(m=MONTH)
        .values("m")
        .annotate(x=Max("count") - Min("count"))
        .order_by("m"),
        "wrapped key": rows.order_by().annotate(w=NEXT).values("w").annotate(n=Count("id"), z=Sum("ratio") * 2.0),
        "two keys": rows.order_by().annotate(d=DAY).values("d", "site").annotate(x=Coalesce(Sum("count"), 0)),
        "rank of a month": rows.order_by()
        .annotate(m=MONTH)
        .values("m")
        .annotate(n=Count("id"))
        .annotate(r=Window(Rank(), order_by=F("n").desc()))
        .order_by("m"),
        "list of text": sites.annotate(x=StringAgg(Upper("name"), COMMA, order_by=MONTH)),
        "list of a day": sites.annotate(x=ArrayAgg(NEXT, filter=Q(start__year=2024), order_by=ExtractDay("start"))),
        "spread": sites.annotate(x=StdDev("ratio"), y=Variance(ExtractDay("start"))),
    }


def windows(rows):
    return {
        "partition by month": rows.annotate(x=Window(Count("id"), partition_by=MONTH)),
        "order by month": rows.annotate(x=Window(RowNumber(), order_by=[MONTH.desc(), F("id").asc()])),
        "partition by year": rows.annotate(
            x=Window(Sum("count"), partition_by=[ExtractYear("start"), F("site")], order_by="id")
        ),
        "partition by a wrapper": rows.annotate(x=Window(Max("id"), partition_by=NEXT)),
        "earlier date": rows.annotate(x=Window(Lag(DAY, default=date(2020, 1, 1)), order_by="id")),
        "earlier month": rows.annotate(x=Window(Lag(MONTH), order_by="id")),
        "first text": rows.annotate(x=Window(FirstValue(Concat("name", Value("x"))), order_by="id")),
        "filter by year": rows.annotate(x=Window(Max("count", filter=Q(start__year=2024)), partition_by="site")),
        "with an ordering": rows.annotate(x=Window(RowNumber(), order_by="id")).order_by(TruncDay("end").desc(), "id"),
        "with a comparison": rows.annotate(x=Window(RowNumber(), order_by="id")).filter(GreaterThan(Length("name"), 2)),
        "with only()": rows.only("day").annotate(x=Window(RowNumber(), order_by="id")),
    }


def rows_of(rows):
    """Orderings, filters and columns that share a function."""
    return {
        "order by a month": rows.order_by(MONTH.desc(nulls_last=True), "id"),
        "order by another part": rows.annotate(x=DAY).order_by(ExtractDay("start"), "id"),
        "order by a condition": rows.order_by(Case(When(count__gt=66, then=MONTH), default=F("start")), "id"),
        "compare a date": rows.filter(LessThan(DAY, F("day"))),
        "exclude a day": rows.exclude(GreaterThan(ExtractDay("start"), 5)),
        "select a comparison": rows.annotate(x=GreaterThan(ExtractDay("start"), 5)),
        "select a condition": rows.annotate(x=Q(start__date=date(2024, 1, 31)) | Q(count=66)),
        "wrap a condition": rows.annotate(
            x=ExpressionWrapper(Q(count=66) ^ Q(count__gt=67), output_field=BooleanField())
        ),
        "case with a date": rows.annotate(x=Case(When(start__date=date(2024, 1, 31), then=Value(1)), default=Value(0))),
        "month and year": rows.annotate(x=MONTH).filter(start__year=2024, count__lt=F("count") + 1),
        "aware value": rows.annotate(x=MONTH).filter(x__gt=_moment(2024, 3, 1)),
        "one of two": rows.annotate(x=MONTH).filter(
            Q(x=_moment(2024, 1, 31, 23, 30)) | Q(start__date=date(2024, 1, 31))
        ),
        "some columns": rows.defer("note").annotate(x=Concat("name", Value("x"))).filter(start__year=2024),
    }


def inner(rows):
    """Subqueries that contain functions, groups, windows and lookups of dates."""

    def same(**filters):
        return rows.order_by().filter(site=OuterRef("site"), **filters)

    def first(rows, name):
        return Subquery(rows.order_by("id").values(name)[:1])

    site = same().values("site")
    return {
        "exists in a year": rows.filter(Exists(same(start__year=2024))),
        "exists on a date": rows.annotate(x=Exists(same(start__date=date(2024, 1, 31)))),
        "exists with a pattern": rows.filter(Exists(rows.filter(name__icontains=OuterRef("name")))),
        "month": rows.annotate(x=first(same().annotate(m=MONTH), "m")),
        "date": rows.annotate(x=first(same().annotate(m=DAY), "m")),
        "round": rows.annotate(x=first(same().annotate(m=Round("ratio", 1)), "m")),
        "count": rows.annotate(x=Subquery(site.annotate(n=Count("id")).values("n"))),
        "month of a group": rows.annotate(x=Subquery(site.annotate(n=Max(MONTH)).values("n"))),
        "sum of a group": rows.annotate(x=Subquery(site.annotate(n=Sum("count") + 1).values("n"))),
        "count in a year": rows.annotate(
            x=Subquery(same(start__year=2024).values("site").annotate(n=Count("id")).values("n"))
        ),
        "window": rows.annotate(x=first(same().annotate(r=Window(Max(MONTH), partition_by="site")), "r")),
        "coalesce": rows.annotate(x=Coalesce(first(same(), "count"), 0)),
        "in a year": rows.filter(id__in=rows.filter(start__year=2024).values("id")),
        "in months": rows.filter(start__in=rows.annotate(m=MONTH).values("m")),
        "in large groups": rows.filter(site__in=_by_site(rows).annotate(n=Count("id")).filter(n__gt=1).values("site")),
        "in one of two": rows.filter(id__in=rows.filter(Q(count__gt=F("site")) | Q(name="ada")).values("id")),
        "in one, not both": rows.filter(id__in=rows.filter(Q(count=66) ^ Q(site=1)).values("id")),
        "in a comparison": rows.filter(id__in=rows.filter(GreaterThan(Length("name"), 2)).values("id")),
        "in a union": rows.filter(
            id__in=rows.order_by()
            .filter(start__year=2024)
            .values("id")
            .union(rows.order_by().filter(name="ada").values("id"))
        ),
        "after a month": rows.filter(start__gt=first(rows.annotate(m=MONTH), "m")),
        "above a mean": rows.filter(count__gt=Subquery(_by_site(rows).annotate(a=Avg("count")).values("a")[:1])),
        "exists, then order": rows.annotate(x=Exists(same(start__year=2024))).order_by(MONTH, "id"),
    }


def targets(rows):
    """The lookup ``site__id`` reads the column of the key, but Django does not group by it a second time."""
    counted = _by_site(rows).annotate(n=Count("id"))
    return {
        "one of two": counted.filter(Q(n=2) | Q(site__id=1)),
        "not both": counted.exclude(n=2, site__id=1),
        "an alias on the right": counted.filter(site__id=F("n")),
        "a comparison": counted.filter(Q(GreaterThan(F("n"), 1)) | Q(site__id=1)),
        "a nested alias": counted.filter(Q(site_id__lt=F("n")) | Q(site__id=1)),
        "rows": rows.annotate(n=Count("id")).filter(Q(n=2) | Q(site__id=1)),
        "all of them": counted.filter(n=2, site__id=1),
        "no aggregate": rows.annotate(x=NEXT).filter(Q(count=66) | Q(site__id=1)),
    }


def declined(rows):
    """Django renders these shapes. The rows must stay the same."""
    sites = _by_site(rows)
    return {
        # Django groups by the date, not by its column.
        "having a date": sites.annotate(n=Count("id")).filter(Q(n=2) | Q(start__date=date(2024, 1, 31))),
        "key of a function": sites.annotate(x=Sum("count") + Length("name")),
        "wrapped key": sites.annotate(x=Sum("count") + ExpressionWrapper(F("site"), output_field=IntegerField())),
        "year of the maximum": sites.annotate(x=ExtractYear(Max("start"))).filter(x=2024),
        "nulls of a window": rows.annotate(x=Window(RowNumber(), order_by=F("end").desc(nulls_last=True))),
        "order of a subquery": rows.annotate(
            x=Subquery(rows.filter(site=OuterRef("site")).order_by(F("end").desc(nulls_last=True)).values("id")[:1])
        ),
    }


@pytest.fixture(params=["UTC", TOKYO, None], ids=["utc", "tokyo", "naive"])
def zone(request):
    """Give a function that sets the time zone of a read."""
    if request.param is not None:
        yield lambda: active.override(request.param)
        return
    with override_settings(USE_TZ=False):
        connections[pg.ALIAS].close()
        yield nullcontext
    connections[pg.ALIAS].close()


@pytest.mark.parametrize("shapes", [groups, windows, rows_of, inner, targets, declined])
def test_mixed_shapes_keep_django_sql(shifts, zone, shapes):  # noqa: F811 - the imported fixture
    terminals = (
        ("all", "count") if shapes in (groups, targets, declined) else ("all", "first", "last", "count", "exists")
    )
    expected, results = {}, {}
    with zone():
        for name in shapes(shifts()):
            expected[name] = {terminal: django_sql(shapes(shifts())[name], terminal) for terminal in terminals}
            results[name] = sorted(map(plain, shapes(shifts())[name]), key=repr)
    prepared = shapes(shifts())
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with zone():
            fresh = shapes(shifts())
            for name, statements in expected.items():
                assert is_plan(fresh[name]) or shapes in (targets, declined), name
                for query in (fresh[name], prepared[name], prepared[name].all(), prepared[name].all()):
                    for terminal, (sql, params) in statements.items():
                        native = compile_rows(query, terminal)
                        if native is None:
                            # A prebuilt query can use the resolved compiler.
                            assert query is not fresh[name] or shapes in (targets, declined), (name, terminal)
                            continue
                        assert shapes is not declined, name
                        assert native[:2] == (sql, params), (name, terminal)
                        assert [type(p) for p in native[1]] == [type(p) for p in params], (name, terminal)
                    got = [plain(row) async for row in query.all()]
                    assert sorted(got, key=repr) == results[name], name
        return {"ok": True}

    check(api)


def test_a_group_keeps_the_time_of_each_read(shifts):  # noqa: F811 - the imported fixture
    rows = _by_site(shifts()).annotate(x=Max(Now()) - Min("start"))
    api = BoltAPI()

    @api.get("/read")
    async def read():
        first, second = [[row["x"] async for row in rows.all()] for _ in range(2)]
        assert all(later > earlier for earlier, later in zip(first, second, strict=True))
        return {"ok": True}

    check(api)


def test_an_ordering_reuses_the_join_of_a_filter(shifts):  # noqa: F811 - the imported fixture
    rows = shifts()
    ordered = [
        rows.filter(site=1).order_by("site__name", "id"),
        rows.filter(site_id=1).order_by("-site__name", "id").reverse(),
        rows.exclude(site=1).order_by("site__name", "id"),
        rows.filter(Q(site=1) | Q(count=66)).order_by("site__name", "id"),
        rows.filter(~Q(site=1) & Q(site__isnull=False)).order_by("site__name", "id"),
        rows.filter(site=1).order_by(Upper("site__name").desc(nulls_last=True), "id"),
        rows.filter(site=1).order_by(Upper("site__name"), "id").values("id"),
    ]
    check_sql(ordered, ("all", "first", "last", "count", "exists"))


def test_a_public_read_leaves_the_joins_of_an_ordering(shifts):  # noqa: F811 - the imported fixture
    connection = connections[pg.ALIAS]
    rows = shifts()
    cases = []
    for order in (("site__name",), ("-site__name", "id"), (Upper("site__name"), "id")):
        for query in (rows.all(), rows.filter(site=1), rows.exclude(site=1), rows.filter(site__name="x")):
            read, compiled = query.order_by(*order), query.order_by(*order)
            assert read.query is not None
            cases.append((read, compiled, compiled.query.get_compiler(connection=connection).as_sql()))
    limited = rows.order_by("site__name")[:2]
    union = limited.union(rows.filter(count=1).order_by("-site__name")[:2])
    cases.append((union, None, union.all().query.get_compiler(connection=connection).as_sql()))
    api = BoltAPI()

    @api.get("/read")
    async def read_all():
        for read, _, expected in cases:
            found = _orm_native.compile_select(read, connections[pg.ALIAS], "all")
            assert found is not None, expected
            assert found[:2] == expected
        return {"ok": True}

    check(api)
    for read, compiled, _ in cases[:-1]:
        for name in ("alias_map", "table_map", "alias_refcount"):
            assert list(getattr(read.query, name)) == list(getattr(compiled.query, name))
        assert read.query.alias_refcount == compiled.query.alias_refcount
        later = [django_sql(query.filter(site__name="y"), "all") for query in (read, compiled)]
        assert later[0] == later[1]
