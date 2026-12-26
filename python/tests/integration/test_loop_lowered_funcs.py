"""The date, text and number functions compile natively, with the SQL and the rows of Django."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from django.db import connections, models
from django.db.models import (
    Avg,
    BooleanField,
    Case,
    CharField,
    Count,
    DateField,
    DateTimeField,
    DecimalField,
    DurationField,
    ExpressionWrapper,
    F,
    FloatField,
    IntegerField,
    Max,
    Min,
    Q,
    Sum,
    TextField,
    TimeField,
    Value,
    When,
)
from django.db.models.expressions import DurationExpression, TemporalSubtraction
from django.db.models.functions import (
    Abs,
    Cast,
    Chr,
    Coalesce,
    Concat,
    Exp,
    Extract,
    ExtractDay,
    ExtractHour,
    ExtractIsoWeekDay,
    ExtractIsoYear,
    ExtractMinute,
    ExtractMonth,
    ExtractQuarter,
    ExtractSecond,
    ExtractWeek,
    ExtractWeekDay,
    ExtractYear,
    Left,
    Length,
    Ln,
    Lower,
    LPad,
    Mod,
    Now,
    Ord,
    Power,
    Repeat,
    Replace,
    Reverse,
    Right,
    Round,
    RPad,
    Sign,
    Sqrt,
    StrIndex,
    Substr,
    Trunc,
    TruncDate,
    TruncDay,
    TruncHour,
    TruncMinute,
    TruncMonth,
    TruncQuarter,
    TruncSecond,
    TruncTime,
    TruncWeek,
    TruncYear,
    Upper,
)
from django.db.models.lookups import Exact
from django.test.utils import isolate_apps, override_settings, register_lookup
from django.utils import timezone as active

from django_bolt import BoltAPI, _orm_native

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check, django_calls
from .test_loop_private_lowering import check_sql, compile_rows, django_sql

pytestmark = pytest.mark.postgres
on_loop = pg.on_loop
loop_selects = pg.loop_selects
BINDINGS = pytest.mark.parametrize(
    "on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True
)
TOKYO = ZoneInfo("Asia/Tokyo")
KOLKATA = timezone(timedelta(hours=5, minutes=30))
MORNING = datetime(2024, 1, 31, 23, 30, tzinfo=UTC)
TRUNCATES = (TruncYear, TruncQuarter, TruncMonth, TruncWeek, TruncDay)
CLOCK_TRUNCATES = (TruncHour, TruncMinute, TruncSecond)
EXTRACTS = (
    ExtractYear,
    ExtractIsoYear,
    ExtractQuarter,
    ExtractMonth,
    ExtractWeek,
    ExtractWeekDay,
    ExtractIsoWeekDay,
    ExtractDay,
)
CLOCK_EXTRACTS = (ExtractHour, ExtractMinute, ExtractSecond)


@pytest.fixture
def shifts(on_loop):
    """Give a function that starts a query. Some rows have no dates, numbers or text."""
    with isolate_apps():

        class Site(models.Model):
            name = models.CharField(max_length=20)
            opened = models.DateTimeField()

            class Meta:
                app_label = "tests"

        class Shift(models.Model):
            day = models.DateField(null=True)
            clock = models.TimeField(null=True)
            start = models.DateTimeField()
            end = models.DateTimeField(null=True)
            length = models.DurationField(null=True)
            count = models.IntegerField(null=True)
            ratio = models.FloatField(null=True)
            cost = models.DecimalField(max_digits=8, decimal_places=2, null=True)
            name = models.CharField(max_length=20, null=True)
            note = models.TextField(null=True)
            mail = models.EmailField(null=True)
            site = models.ForeignKey(Site, models.CASCADE, null=True)

            class Meta:
                app_label = "tests"

        connection = connections[pg.ALIAS]
        with connection.schema_editor() as editor:
            editor.create_model(Site)
            editor.create_model(Shift)
        rows = Shift.objects.using(pg.ALIAS)
        site = Site.objects.using(pg.ALIAS).create(name="Hall", opened=MORNING)
        for i in range(6):
            rows.create(
                day=None if i == 4 else date(2023 + i % 3, 1 + 2 * i, 28),
                clock=None if i == 3 else time(3 * i, i, i, i),
                start=MORNING + timedelta(days=40 * i, hours=i, seconds=i, microseconds=i),
                end=None if i == 2 else MORNING + timedelta(days=41 * i, minutes=i),
                length=None if i == 1 else timedelta(days=i, seconds=61 * i),
                count=None if i == 5 else i + 65,
                ratio=None if i == 5 else i / 4 - 0.6,
                cost=None if i == 5 else Decimal(i) / 8 + 1,
                name=None if i == 5 else ["ada", "Bob a", "", "Éa%", "x_y"][i],
                note="abc" * i or None,
                mail=f"a{i % 2}@example.com",
                site=site if i else None,
            )
        try:
            yield lambda: Shift.objects.using(pg.ALIAS).order_by("id")
        finally:
            with connection.schema_editor() as editor:
                editor.delete_model(Shift)
                editor.delete_model(Site)


def dates(rows):
    kinds = {
        f"{cls.__name__} of {name}": rows.annotate(x=cls(name))
        for classes, names in (
            (TRUNCATES + EXTRACTS, ("day", "start", "end")),
            (CLOCK_TRUNCATES + CLOCK_EXTRACTS, ("clock", "start", "end")),
            ((ExtractDay, *CLOCK_EXTRACTS), ("length",)),
        )
        for cls in classes
        for name in names
    }
    month = TruncMonth("start")
    return {
        **kinds,
        "kind": rows.annotate(x=Trunc("start", "month"), y=Trunc("clock", "hour")),
        "lookup name": rows.annotate(x=Extract("day", "month"), y=Extract("start", "week_day")),
        "time zone": rows.annotate(x=TruncDay("start", tzinfo=TOKYO), y=ExtractHour("start", tzinfo=KOLKATA)),
        "time zone of a cast": rows.annotate(x=TruncDate("start", tzinfo=TOKYO), y=TruncTime("start", tzinfo=TOKYO)),
        "date output": rows.annotate(x=TruncMonth("start", output_field=DateField())),
        "positional output": rows.annotate(x=TruncMonth("start", DateField()), y=TruncHour("start", TimeField())),
        "casts": rows.annotate(x=TruncDate("start"), y=TruncTime("start")),
        "now": rows.annotate(x=ExtractMonth(Now()), y=TruncYear(Now())),
        "values": rows.annotate(x=month).values("x", "id"),
        "inline values": rows.values(x=month),
        "inline values list": rows.values_list("id", month),
        "flat": rows.annotate(x=month).values_list("x", flat=True),
        "filter of a date": rows.annotate(x=TruncDate("start")).filter(x__gte=date(2024, 3, 1), x__lt=date(2025, 1, 1)),
        "equal date": rows.annotate(x=TruncDate("start")).filter(x=date(2024, 1, 31)),
        "filter of a time": rows.annotate(x=TruncTime("start")).filter(x__gt=time(1)),
        "filter of an instant": rows.annotate(x=month).filter(x__gte=datetime(2024, 3, 1, tzinfo=UTC)),
        "or": rows.annotate(x=TruncMonth("day")).filter(Q(x=date(2023, 1, 1)) | Q(count=66)),
        "exclude": rows.annotate(x=TruncMonth("day")).exclude(x=date(2023, 1, 1)),
        "not null": rows.annotate(x=TruncMonth("end")).filter(x__isnull=False),
        "filter of a number": rows.annotate(x=ExtractMonth("start")).filter(x__in=[1, 3], x__gt=0),
        "filter of a kind": rows.annotate(x=Extract("start", "year")).filter(x=2024),
        "order": rows.annotate(x=month).order_by("-x", "id"),
        "hidden order": rows.alias(x=TruncDate("start")).order_by("x", "id"),
        "slice": rows.annotate(x=month).order_by("x", "id")[1:3],
        "reference": rows.annotate(m=month, x=F("m"), y=ExtractMonth("m")),
        "joined": rows.annotate(x=TruncMonth("site__opened")),
        "nested": rows.annotate(x=TruncYear(TruncMonth("start")), y=TruncMonth(Coalesce("end", "start"))),
        "in a function": rows.annotate(x=Coalesce(TruncMonth("end"), month)),
        "in a case": rows.annotate(x=Case(When(count__gt=66, then=month), default=F("start"))),
        "in arithmetic": rows.annotate(x=ExtractYear("start") * 100 + ExtractMonth("start")).order_by("-x"),
        "cast": rows.annotate(
            a=Cast("start", DateField()), b=Cast("start", TimeField()), c=Cast("day", DateTimeField())
        ),
        "literals": rows.annotate(a=Value(date(2024, 1, 1)), b=Value(MORNING), c=Value(time(3)), d=Value(timedelta(1))),
    }


def texts(rows):
    return {
        "pair": rows.annotate(x=Concat("name", "name")),
        "three": rows.annotate(x=Concat("name", Value(" - "), "name")),
        "mixed": rows.annotate(x=Concat("name", Value("#"), "note", "count", "start", output_field=TextField())),
        "numbers": rows.annotate(x=Concat("count", "count", output_field=CharField())),
        "replace": rows.annotate(x=Replace("name", Value("a"), Value("o")), y=Replace("name", Value("a"))),
        "reverse": rows.annotate(x=Reverse("name"), y=Reverse("note")),
        "substring": rows.annotate(x=Substr("name", 2), y=Substr("name", 1, 2), z=Substr("name", 1, length=F("count"))),
        "ends": rows.annotate(x=Left("name", 2), y=Right("name", 2)),
        "pad": rows.annotate(x=LPad("name", 8), y=RPad("name", 8, Value("*"))),
        "number to pad": rows.annotate(x=LPad(Cast("count", CharField()), 5, Value("0"))),
        "repeat": rows.annotate(x=Repeat("name", 2), y=Repeat("name", F("count") - 64)),
        "position": rows.annotate(x=StrIndex("name", Value("a"))).filter(x__gt=0).order_by("-x", "id"),
        "characters": rows.filter(count__isnull=False).annotate(x=Chr("count"), y=Ord("mail")).filter(y=97),
        "nested": rows.annotate(x=Upper(Concat(Lower("name"), Value("x"))), y=Length(Left("name", 3))),
        "in a function": rows.annotate(x=Coalesce(Left("name", 1), Value("?"))),
        "in arithmetic": rows.annotate(x=StrIndex("mail", Value("@")) + 1),
        "in a case": rows.annotate(x=Case(When(count__gt=66, then=Concat("name", Value("!"))), default=Value("-"))),
        "filter": rows.annotate(x=Concat("name", Value("!"))).filter(x="ada!"),
        "contains": rows.annotate(x=Concat("name", Value("!"))).filter(x__icontains="A%"),
        "membership": rows.annotate(x=Left("name", 1)).filter(x__in=["a", "x"]),
        "order": rows.annotate(x=Concat("name", Value("!"))).order_by("-x", "id"),
        "hidden order": rows.alias(x=Substr("name", 2)).order_by("x", "id"),
        "values": rows.values("id", x=Concat("name", Value("!"))),
        "joined": rows.annotate(x=Concat("site__name", Value("/"), "name")),
    }


def numbers(rows):
    day = timedelta(days=1)
    real = FloatField()
    return {
        "round of a float": rows.annotate(x=Round("ratio"), y=Round("ratio", 1)).order_by("-x", "id"),
        "round": rows.annotate(x=Round(F("ratio") * 2, precision=1), y=Round("cost", 1), z=Round("count", -1)),
        "remainder": rows.annotate(x=Mod("count", 3), y=Mod("ratio", 0.5), z=Mod("cost", 2)),
        "power": rows.annotate(x=Power("count", 2), y=Power("ratio", 2.0), z=Power("cost", 2)),
        "sign": rows.annotate(x=Sign("count"), y=Sign("ratio"), z=Sign("cost")).filter(x=1),
        "roots": rows.annotate(x=Sqrt("count"), y=Exp("ratio"), z=Ln("cost")).order_by("y", "id"),
        "nested": rows.annotate(x=Coalesce(Sqrt(Abs("ratio")), 0.0)),
        "cast to a length": rows.annotate(x=Cast("name", CharField(max_length=2))).filter(x="ad"),
        "cast to a decimal": rows.annotate(x=Cast("ratio", DecimalField(max_digits=8, decimal_places=2))),
        "typed product": rows.annotate(x=ExpressionWrapper(F("count") * F("ratio"), output_field=real)).filter(x__gt=0),
        "mixed product": rows.annotate(x=ExpressionWrapper(F("cost") * F("ratio") + 1, output_field=real)),
        "typed column": rows.annotate(x=ExpressionWrapper(F("count"), output_field=real)).order_by("-x", "id"),
        "nested wrapper": rows.annotate(
            x=ExpressionWrapper(ExpressionWrapper(F("count") + 1, output_field=IntegerField()), real)
        ),
        "wrapper in a function": rows.annotate(x=Coalesce(ExpressionWrapper(F("count") * F("cost"), real), 1.5)),
        "wrapper of a function": rows.annotate(x=ExpressionWrapper(Upper("name"), CharField())).filter(x="ADA"),
        "condition": rows.annotate(x=ExpressionWrapper(Q(count__gt=66), output_field=BooleanField())),
        "two conditions": rows.annotate(
            x=ExpressionWrapper(Q(count__gt=66) | Q(site__name="Hall"), output_field=BooleanField())
        ).filter(x=True),
        "filter by a condition": rows.annotate(x=ExpressionWrapper(Q(count__gt=66), BooleanField())).filter(x=False),
        "order by a condition": rows.annotate(x=ExpressionWrapper(Q(count__gt=66), BooleanField())).order_by(
            "-x", "id"
        ),
        "elapsed": rows.annotate(x=F("end") - F("start")).filter(x__gte=day).order_by("-x", "id"),
        "typed elapsed": rows.annotate(x=ExpressionWrapper(F("end") - F("start"), DurationField())).filter(x__gt=day),
        "differences": rows.annotate(x=F("day") - F("day"), y=F("clock") - F("clock")),
        "later": rows.annotate(x=F("start") + day, y=F("start") - day, z=F("clock") + timedelta(hours=1)),
        "later date": rows.annotate(x=F("day") + day, y=ExpressionWrapper(F("day") + day, DateField())),
        "column of a duration": rows.annotate(x=F("start") + F("length"), y=F("length") + F("end")),
        "durations": rows.annotate(x=F("length") + F("length"), y=F("length") - day),
        "typed durations": rows.annotate(x=ExpressionWrapper(F("length") * 2, DurationField())),
        "unit of a later instant": rows.annotate(x=TruncDay(F("start") + day)),
        "part of a difference": rows.annotate(x=ExtractDay(F("end") - F("start"))),
        "difference of functions": rows.annotate(x=TruncDate("end") - TruncDate("start")),
        "elapsed or zero": rows.annotate(x=Coalesce(F("end") - F("start"), Value(timedelta(0)))),
        "case": rows.annotate(x=Case(When(count__gt=66, then=F("end") - F("start")), default=F("length"))),
    }


def groups(rows):
    plain = rows.order_by()
    month = TruncMonth("start")
    return {
        "report": rows.annotate(m=TruncMonth("start")).values("m").annotate(n=Count("id")).order_by("m"),
        "report of dates": rows.annotate(m=TruncMonth("day")).values("m").annotate(n=Sum("count")).order_by("-m"),
        "unordered": plain.values(m=TruncDate("start")).annotate(n=Count("id")),
        "two units": rows.annotate(y=TruncYear("start"), m=month)
        .values("y", "m")
        .annotate(n=Count("id"))
        .order_by("y", "m"),
        "two numbers": (
            rows.annotate(y=ExtractYear("start"), m=ExtractMonth("start"))
            .values("y", "m")
            .annotate(n=Count("id"))
            .order_by("y", "m")
        ),
        "having": plain.annotate(m=month).values("m").annotate(n=Count("id")).filter(n__gt=0).order_by("-n", "m"),
        "filtered count": (
            plain.annotate(m=month).values("m").annotate(n=Count("id", filter=Q(count__gt=66))).order_by("m")
        ),
        "aggregates of dates": plain.values("site").annotate(x=Max(TruncMonth("start")), y=Min(TruncDate("start"))),
        "count of dates": plain.values("site").annotate(n=Count(TruncDate("start"), distinct=True)),
        "aggregate of an alias": plain.annotate(m=month).values("site").annotate(x=Max("m")),
        "sum of numbers": plain.values("site").annotate(n=Sum(ExtractDay("start"))),
        "now": plain.values(x=Now()).annotate(n=Count("id")).values("n"),
        "initials": rows.values(x=Left("name", 1)).annotate(n=Count("id")).order_by("x"),
        "two texts": plain.values(x=Concat("name", Value("a")), y=Concat("name", Value("b"))).annotate(n=Count("id")),
        "greatest text": plain.values("site").annotate(x=Max(Concat("name", Value("!")))),
        "sum of a product": plain.values("site").annotate(
            x=Sum(ExpressionWrapper(F("count") * F("ratio"), output_field=FloatField()))
        ),
        "mean time": plain.values("site").annotate(x=Avg(F("end") - F("start"))),
        "wrapper key": (
            rows.values(x=ExpressionWrapper(F("count") + 1, output_field=IntegerField()))
            .annotate(n=Count("id"))
            .order_by("x")
        ),
        "wrapper and rows": plain.annotate(x=ExpressionWrapper(F("count") + 1, IntegerField())).annotate(n=Count("id")),
        "wrapped column and rows": (
            plain.annotate(x=ExpressionWrapper(F("count"), FloatField())).annotate(n=Count("id"))
        ),
        "condition key": (
            rows.values(x=ExpressionWrapper(Q(count__gt=66), BooleanField())).annotate(n=Count("id")).order_by("x")
        ),
        "condition and rows": plain.annotate(x=ExpressionWrapper(Q(count=66), BooleanField())).annotate(n=Count("id")),
        "elapsed key": rows.annotate(x=F("day") - F("day")).values("x").annotate(n=Count("id")).order_by("x"),
        "rounded": rows.values(x=Round("ratio")).annotate(n=Count("id")).order_by("-x"),
        # The second annotation shares the column object of the selected value.
        "shared column": (
            plain.annotate(x=Lower("name")).annotate(y=F("count")).values("x", "count").annotate(n=Count("id"))
        ),
        "positions": plain.values("site").annotate(n=Sum(StrIndex("name", Value("a")))),
    }


SHAPES = pytest.mark.parametrize("shapes", [dates, texts, numbers, groups], ids=lambda shapes: shapes.__name__)


def plain(row):
    if isinstance(row, models.Model):
        row = {key: value for key, value in vars(row).items() if key != "_state"}
    values = list(row.values()) if type(row) is dict else list(row) if isinstance(row, tuple) else [row]
    return [(type(v), repr(v), getattr(v, "tzinfo", None)) for v in values]


def is_plan(rows):
    return isinstance(rows._query, _orm_native._Pending)


def compare(rows, shapes):
    """Read each query as fresh, as prepared, and after Django compiled it."""
    terminals = ("all", "count") if shapes is groups else ("all", "first", "last", "count", "exists")
    expected = {}
    for name, query in shapes(rows()).items():
        used = ("all", "count") if query.query.is_sliced else terminals
        expected[name] = {terminal: django_sql(shapes(rows())[name], terminal) for terminal in used}
    queries = {name: query.query for name, query in shapes(rows()).items()}
    for query in queries.values():
        query.get_compiler(using=pg.ALIAS).as_sql()
    results = {name: sorted(map(plain, query), key=repr) for name, query in shapes(rows()).items()}
    compiled_before = shapes(rows())
    for query in compiled_before.values():
        query.query.get_compiler(using=pg.ALIAS).as_sql()
    prepared = shapes(rows())
    for query in prepared.values():
        assert not is_plan(query)
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls() as calls:
            fresh = shapes(rows())
            for name, statements in expected.items():
                for kind, query in (("fresh", fresh), ("prepared", prepared), ("read", compiled_before)):
                    assert is_plan(query[name]) == (kind == "fresh"), (name, kind)
                    for terminal, (sql, params) in statements.items():
                        native = compile_rows(query[name], terminal)
                        assert native is not None, (name, kind, terminal)
                        assert native[:2] == (sql, params), (name, kind, terminal)
                        assert [type(p) for p in native[1]] == [type(p) for p in params], (name, kind, terminal)
        assert not calls, calls
        for name, want in results.items():
            for kind, query in (("fresh", fresh), ("prepared", prepared), ("read", compiled_before)):
                got = [plain(row) async for row in query[name].all()]
                assert sorted(got, key=repr) == want, (name, kind)
        for name, query in shapes(rows()).items():
            # The plan replays to the Query that Django itself builds.
            replayed, want = query.query, queries[name]
            assert django_sql(query, "all") == expected[name]["all"], name
            assert list(map(repr, replayed.annotations.values())) == list(map(repr, want.annotations.values())), name
            assert replayed.annotations.keys() == want.annotations.keys(), name
            assert replayed.alias_refcount == want.alias_refcount, name
            if want.group_by is None:
                assert replayed.annotations == want.annotations, name
        return {"ok": True}

    check(api)


@BINDINGS
@SHAPES
def test_functions_match_django(shifts, shapes):
    compare(shifts, shapes)


@pytest.mark.parametrize("zone", ["America/St_Johns", TOKYO, timezone(timedelta(hours=-3))], ids=str)
def test_functions_use_the_active_time_zone_of_the_read(shifts, zone):
    def shapes():
        return [
            shifts().annotate(x=TruncDay("start"), y=TruncDate("start"), z=ExtractDay("start"), w=TruncTime("start")),
            shifts().annotate(x=TruncDay("start")).values("x").annotate(n=Count("id")).order_by("x"),
            shifts().annotate(x=TruncDay("start")).filter(x__gt=MORNING),
        ]

    # Django reads the zone when it compiles the query, not when the application makes the query.
    prepared = shapes()
    with active.override(zone):
        expected = [(django_sql(rows, "all"), list(map(plain, rows))) for rows in shapes()]
    assert "UTC" not in expected[0][0][1]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        fresh = shapes()
        with active.override(zone):
            for (sql, values), new, old in zip(expected, fresh, prepared, strict=True):
                for rows in (new, old):
                    assert compile_rows(rows)[:2] == sql
                    assert [plain(row) async for row in rows.all()] == values
        assert compile_rows(fresh[0])[1] != expected[0][0][1]
        return {"ok": True}

    check(api)


def test_functions_without_time_zone_support(shifts):
    connection = connections[pg.ALIAS]

    def shapes(rows):
        return {
            "truncate": rows.annotate(x=TruncMonth("start"), y=TruncHour("start")),
            "casts": rows.annotate(x=TruncDate("start"), y=TruncTime("start")),
            "extract": rows.annotate(x=ExtractHour("start")).filter(x__gte=0),
            "output": rows.annotate(x=TruncMonth("start", output_field=DateField())),
            "group": rows.annotate(x=TruncMonth("start")).values("x").annotate(n=Count("id")).order_by("x"),
        }

    aware = shifts().annotate(x=TruncMonth("start"))
    with override_settings(USE_TZ=False):
        connection.close()
        compare(shifts, shapes)
    connection.close()
    check_sql([aware], ("all",))


def test_a_filter_by_an_alias(shifts):
    def shapes():
        rows = shifts()
        return [
            rows.annotate(x=TruncMonth("start")).filter(end__gt=F("x")),
            rows.annotate(x=Now()).filter(start__lt=F("x")).values("id"),
            rows.annotate(x=Left("name", 1)).filter(name__gt=F("x")),
        ]

    prepared = shapes()
    expected = [(django_sql(rows, "all"), list(map(plain, rows))) for rows in shapes()]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for new, old, (sql, values) in zip(shapes(), prepared, expected, strict=True):
            assert compile_rows(new)[:2] == sql
            for rows in (new, old):
                assert [plain(row) async for row in rows.all()] == values
        return {"ok": True}

    check(api)


def test_a_change_of_the_setting_does_not_use_an_old_plan(shifts):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        rows = shifts().annotate(x=TruncMonth("start"))
        assert compile_rows(rows) is not None
        with override_settings(USE_TZ=False):
            assert compile_rows(rows) is None
        assert compile_rows(rows) is not None
        return {"ok": True}

    check(api)


@BINDINGS
def test_plain_dates_methods_match_django(shifts, loop_selects):
    def shapes():
        return [
            shifts().dates("day", "month"),
            shifts().dates("start", "year", order="DESC"),
            shifts().datetimes("start", "day"),
            shifts().datetimes("start", "hour", tzinfo=TOKYO),
        ]

    prepared = shapes()
    expected = [list(map(plain, rows)) for rows in shapes()]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for new, old, want in zip(shapes(), prepared, expected, strict=True):
            for rows in (new, old):
                assert [plain(row) async for row in rows] == want
        return {"ok": True}

    check(api)
    assert len(loop_selects) == 8


def invalid(rows):
    """Django rejects these calls."""
    return {
        "clock of a date": lambda: rows.annotate(x=TruncHour("day")),
        "date of a clock": lambda: rows.annotate(x=TruncMonth("clock")),
        "time zone of a date": lambda: rows.annotate(x=ExtractMonth("day", tzinfo=TOKYO)),
        "instant of a date": lambda: rows.annotate(x=TruncMonth("day", output_field=DateTimeField())),
        "truncated number": lambda: rows.annotate(x=TruncMonth("count")),
        "extract from a number": lambda: rows.annotate(x=ExtractMonth("count")),
        "month of a duration": lambda: rows.annotate(x=ExtractMonth("length")),
        "hour of a date": lambda: rows.annotate(x=ExtractHour("day")),
        "unknown unit": lambda: rows.annotate(x=Extract("start", "century; SELECT 1")),
        "unknown kind": lambda: rows.annotate(x=Trunc("start", "century; SELECT 1")),
        "output of a cast": lambda: rows.annotate(x=TruncDate("start", output_field=DateField())),
        "time as a date": lambda: rows.annotate(x=TruncDate("clock")),
        "mixed text": lambda: rows.annotate(x=Concat("name", "note")).filter(x="a"),
        "sum of dates": lambda: rows.annotate(x=F("start") + F("start")).filter(x=1),
        "untyped duration": lambda: rows.annotate(x=F("length") * 2).order_by("x"),
        "mixed numbers": lambda: rows.annotate(x=F("cost") * F("ratio")).filter(x=1),
        "underscore before a lookup": lambda: rows.annotate(n_=Count("id")).filter(n___gt=1),
        "root of a text": lambda: rows.annotate(x=Sqrt("name")),
        "root of a negative number": lambda: rows.annotate(x=Sqrt("ratio")),
        "text of a number": lambda: rows.annotate(x=Concat("name", "count")).order_by("x"),
        "negative length": lambda: rows.annotate(x=LPad("name", -1)),
        "position from zero": lambda: rows.annotate(x=Substr("name", 0)),
    }


def test_errors_come_from_django(shifts):
    def failure(call):
        try:
            return list(call())
        except Exception as error:
            return type(error), str(error)

    expected = {name: failure(call) for name, call in invalid(shifts()).items()}
    # A few of these are only invalid on some versions of Django.
    assert sum(type(want) is tuple for want in expected.values()) >= 14
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for name, call in invalid(shifts()).items():
            try:
                got = [row async for row in call()]
            except Exception as error:
                got = type(error), str(error)
            assert got == expected[name], name
        return {"ok": True}

    check(api)


def refused(rows):
    """Return the queries that Django must compile."""

    class Own(tuple(TruncMonth.__mro__)[0]):
        pass

    class Zone(ZoneInfo):
        def utcoffset(self, moment):
            return super().utcoffset(moment)

    changed = rows.annotate(x=TruncMonth("start"))
    changed.query.annotations["x"].convert_value = lambda *_: "own"
    cast = Cast("count", CharField(max_length=9))
    named = Left("name", 1)
    named.function = "RIGHT"
    return {
        "subclass": rows.annotate(x=Own("start")),
        "own zone": rows.annotate(x=TruncMonth("start", tzinfo=Zone("Asia/Tokyo"))),
        "extra": rows.annotate(x=TruncMonth("start", is_dst=True)),
        "converter of an instance": changed,
        "function of an instance": rows.annotate(x=named),
        "year": rows.annotate(x=ExtractYear("start")).filter(x=2024),
        "years": rows.annotate(x=ExtractIsoYear("start")).filter(x__gte=2024),
        "wrapped value": rows.annotate(x=ExpressionWrapper(Value(1), output_field=IntegerField())),
        # Django puts the type of the wrapper in the GROUP BY.
        "wrapped cast": rows.annotate(x=ExpressionWrapper(cast, output_field=CharField())).annotate(n=Count("id")),
        "null test of a value": rows.annotate(x=Value("a")).filter(x__isnull=False),
        "lookup of a date": rows.annotate(x=TruncMonth("start")).filter(x__month=1),
    }


def test_other_calls_stay_with_django(shifts):
    prepared = refused(shifts())
    expected = {name: [repr(row.x) for row in rows] for name, rows in refused(shifts()).items()}
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for name, rows in refused(shifts()).items():
            assert compile_rows(prepared[name].all()) is None, name
            assert compile_rows(rows) is None, name
            for query in (rows, prepared[name]):
                assert [repr(row.x) async for row in query.all()] == expected[name], name
        return {"ok": True}

    check(api)


def test_a_changed_class_stays_with_django(shifts, monkeypatch):
    makers = {
        TruncMonth: lambda: shifts().annotate(x=TruncMonth("start")),
        ExtractWeekDay: lambda: shifts().annotate(x=ExtractWeekDay("start")),
        Concat: lambda: shifts().annotate(x=Concat("name", Value("!"))),
        Now: lambda: shifts().annotate(x=Now()),
        StrIndex: lambda: shifts().annotate(x=StrIndex("name", Value("a"))),
        Round: lambda: shifts().annotate(x=Round("ratio", 1)),
        Sqrt: lambda: shifts().annotate(x=Sqrt("count")),
        ExpressionWrapper: lambda: shifts().annotate(x=ExpressionWrapper(F("count") + 1, FloatField())),
        TemporalSubtraction: lambda: shifts().annotate(x=F("end") - F("start")),
        DurationExpression: lambda: shifts().annotate(x=F("start") + timedelta(days=1)),
    }
    prepared = {cls: make() for cls, make in makers.items()}

    def sql(*args, **kwargs):
        return "7", []

    changes = [
        (TruncMonth, "kind", "year"),
        (TruncMonth, "convert_value", sql),
        (TruncMonth, "as_sql", sql),
        (TruncMonth, "get_tzname", sql),
        (ExtractWeekDay, "lookup_name", "iso_week_day"),
        (ExtractWeekDay, "as_sql", sql),
        (ExtractWeekDay, "output_field", FloatField()),
        (Concat, "as_sql", sql),
        (Now, "as_sql", sql),
        (Now, "as_postgresql", sql),
        (StrIndex, "function", "STRPOS"),
        (StrIndex, "as_postgresql", sql),
        (Round, "function", "TRUNC"),
        (Sqrt, "as_sql", sql),
        (ExpressionWrapper, "as_sql", sql),
        (ExpressionWrapper, "get_group_by_cols", sql),
        (TemporalSubtraction, "as_sql", sql),
        (DurationExpression, "as_sql", sql),
    ]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for cls, name, value in changes:
            plan = makers[cls]()
            assert compile_rows(plan) is not None and compile_rows(prepared[cls]) is not None
            with monkeypatch.context() as patch:
                patch.setattr(cls, name, value, raising=False)
                # The class of an operator is not known until the query compiles.
                changed = makers[cls]()
                assert not is_plan(changed) or cls in (TemporalSubtraction, DurationExpression), (cls, name)
                for rows in (plan, changed, prepared[cls]):
                    assert compile_rows(rows.all()) is None, (cls, name)
            assert compile_rows(prepared[cls]) is not None
        return {"ok": True}

    check(api)


def test_a_changed_backend_stays_with_django(shifts, monkeypatch):
    ops = type(connections[pg.ALIAS].ops)
    names = (
        "date_trunc_sql",
        "datetime_trunc_sql",
        "datetime_extract_sql",
        "datetime_cast_date_sql",
        "subtract_temporals",
    )
    prepared = shifts().annotate(
        a=TruncMonth("day"), b=TruncMonth("start"), c=ExtractMonth("start"), d=TruncDate("start"), e=F("day") - F("day")
    )
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for name in names:
            original = vars(ops)[name]
            assert compile_rows(prepared) is not None
            with monkeypatch.context() as patch:
                patch.setattr(ops, name, lambda *args, original=original: original(*args))
                assert compile_rows(prepared) is None, name
        assert compile_rows(prepared) is not None
        return {"ok": True}

    check(api)


def test_a_registered_lookup_of_a_date_function(shifts):
    class Same(Exact):
        lookup_name = "exact"

        def as_sql(self, compiler, connection):
            sql, params = super().as_sql(compiler, connection)
            return f"({sql} OR TRUE)", params

    api = BoltAPI()

    @api.get("/read")
    async def read():
        def rows():
            return shifts().annotate(x=ExtractMonth("start")).filter(x=1)

        assert await rows().acount() == 1
        with register_lookup(ExtractMonth, Same):
            assert await rows().acount() == 6
        assert await rows().acount() == 1
        assert compile_rows(rows()) is not None
        return {"ok": True}

    check(api)
