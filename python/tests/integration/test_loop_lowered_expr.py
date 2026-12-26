"""Case, When and the standard functions compile natively, with the SQL and the rows of Django."""

from __future__ import annotations

from contextlib import contextmanager
from decimal import Decimal

import pytest
from django.core.exceptions import FieldError
from django.db import connections, models
from django.db.models import (
    Avg,
    BigIntegerField,
    Case,
    CharField,
    Count,
    DecimalField,
    F,
    FloatField,
    IntegerField,
    Max,
    Q,
    SlugField,
    Sum,
    TextField,
    Transform,
    Value,
    When,
)
from django.db.models.expressions import CombinedExpression
from django.db.models.functions import (
    MD5,
    Abs,
    Cast,
    Ceil,
    Coalesce,
    Floor,
    Greatest,
    Least,
    Length,
    Lower,
    LTrim,
    NullIf,
    Round,
    RTrim,
    Sin,
    Trim,
    Upper,
)
from django.db.models.lookups import Exact
from django.test.utils import isolate_apps, register_lookup

from django_bolt import BoltAPI, _orm_native
from tests.test_models import Author, BlogPost

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check, django_calls
from .test_loop_private_lowering import check_sql, compile_rows, django_sql

pytestmark = pytest.mark.postgres
on_loop = pg.on_loop
loop_selects = pg.loop_selects
BINDINGS = pytest.mark.parametrize(
    "on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True
)


def authors():
    return Author.objects.using(pg.ALIAS)


def posts():
    return BlogPost.objects.using(pg.ALIAS).order_by("id")


def flag(**options):
    return Case(When(published=True, then=1), default=0, **options)


CASES = {
    "literal": lambda: posts().annotate(x=flag()),
    "text": lambda: posts().annotate(x=Case(When(published=True, then=Value("yes")), default=Value("no"))),
    "without default": lambda: posts().annotate(x=Case(When(published=True, then=Value("yes")))),
    "column": lambda: authors().annotate(x=Case(When(name="Ada", then="email"), default=F("email"))),
    "columns of one class": lambda: posts().annotate(x=Case(When(id=1, then="id"), default=F("id") + 1)),
    "arithmetic": lambda: posts().annotate(x=Case(When(id__gt=1, then=F("id") * 2), default=F("id") - 1)),
    "function": lambda: authors().annotate(x=Case(When(pk=1, then=Lower("name")), default=Upper("name"))),
    "two conditions": lambda: posts().annotate(
        x=Case(When(id__gt=2, then=Value("c")), When(id=2, then=Value("b")), default=Value("a"))
    ),
    "lookups": lambda: posts().annotate(x=Case(When(published=True, title__contains="o", then=1), default=0)),
    "or": lambda: posts().annotate(x=Case(When(Q(id=1) | Q(title="Pools"), then=1), default=0)),
    "not": lambda: posts().annotate(x=Case(When(~Q(id=1), then=1), default=0)),
    "column comparison": lambda: posts().annotate(x=Case(When(id__lte=F("id"), then=1), default=0)),
    "in": lambda: posts().annotate(x=Case(When(id__in=[1, 3], then=1), default=0)),
    "null": lambda: posts().annotate(x=Case(When(title__isnull=True, then=1), default=0)),
    "never true": lambda: posts().annotate(x=Case(When(id__in=[], then=1), When(id=2, then=5), default=0)),
    "always true": lambda: posts().annotate(
        x=Case(When(id=1, then=1), When(~Q(id__in=[]), then=2), When(id=3, then=3), default=0)
    ),
    "output field": lambda: posts().annotate(x=flag(output_field=FloatField())),
    "joined condition": lambda: posts().annotate(x=Case(When(author__name="Ada", then=1), default=0)),
    "joined result": lambda: posts().annotate(x=Case(When(id=1, then="author__name"), default=Value("?"))),
    "nested": lambda: posts().annotate(x=Case(When(id=1, then=flag()), default=Coalesce(flag(), 3))),
    "filter": lambda: posts().annotate(x=flag()).filter(x=1),
    "filter in": lambda: posts().annotate(x=flag()).filter(x__in=[1, 2]),
    "negated filter": lambda: posts().annotate(x=flag()).filter(~Q(x=1)),
    "filter of two conditions": lambda: (
        posts().annotate(x=Case(When(Q(id=1) | Q(id=2), then=1), When(~Q(id=3), then=2), default=0)).filter(x__gte=1)
    ),
    "order": lambda: posts().annotate(x=flag()).order_by("-x", "id"),
    "hidden order": lambda: posts().alias(x=flag()).order_by("x", "id"),
    "values": lambda: posts().annotate(x=flag()).values("id", "x"),
    "values list": lambda: posts().annotate(x=flag()).values_list("x", flat=True),
    "in arithmetic": lambda: posts().annotate(x=flag() + F("id")).filter(x__gt=2),
}

FUNCTIONS = {
    "text functions": lambda: authors().annotate(
        a=Lower("name"), b=Upper("name"), c=Trim("name"), d=LTrim("name"), e=RTrim("bio"), f=Length("name")
    ),
    "email": lambda: authors().annotate(x=Lower("email")),
    "positional": lambda: authors().annotate(x=Coalesce("name", Value("none"))),
    "coalesce": lambda: authors().annotate(x=Coalesce("name", "bio", output_field=TextField())),
    "nullif": lambda: authors().annotate(x=NullIf("name", Value("Ada"))).order_by("id"),
    "greatest": lambda: posts().annotate(x=Greatest("id", "author_id"), y=Least("id", Value(2))),
    "math": lambda: posts().annotate(a=Abs(F("id") - 10), b=Ceil("id"), c=Floor("id"), d=Round("id"), e=Round("id", 1)),
    "nested": lambda: authors().annotate(x=Upper(Trim(Lower("name"))), y=Length(Coalesce("email", "name"))),
    "arithmetic": lambda: authors().annotate(x=Length("name") * 2 + F("id")).filter(x__gt=3),
    "joined": lambda: posts().annotate(x=Lower("author__name")),
    "joined filter": lambda: posts().annotate(x=Lower("author__name")).filter(x__startswith="a", id__gt=0),
    "exact": lambda: authors().annotate(x=Lower("name")).filter(x="ada"),
    "contains": lambda: authors().annotate(x=Lower("name")).filter(x__contains="a_", x__icontains="D"),
    "iexact": lambda: authors().annotate(x=Trim("name")).filter(x__iexact="ADA"),
    "membership": lambda: authors().annotate(x=Lower("name")).filter(x__in=["ada", "bob"]),
    "null": lambda: authors().annotate(x=NullIf("name", Value("Ada"))).filter(x__isnull=True),
    "negated": lambda: authors().annotate(x=NullIf("name", Value("Ada"))).exclude(x="Bob"),
    "or": lambda: authors().annotate(x=Lower("name")).filter(Q(x="ada") | Q(id=2)),
    "length filter": lambda: authors().annotate(x=Length("name")).filter(x__gte=3).order_by("-x", "id"),
    "order": lambda: authors().annotate(x=Lower("name")).order_by("-x"),
    "hidden order": lambda: authors().alias(x=Lower("name")).order_by("x"),
    "values": lambda: authors().annotate(x=Lower("name")).values("x", "id"),
    "values list": lambda: authors().annotate(x=Lower("name")).values_list("x", flat=True).order_by("x"),
    "reference": lambda: posts().annotate(s=Lower("title")).annotate(x=Upper("s"), y=Length(F("s"))),
    "cast": lambda: posts().annotate(
        a=Cast("id", CharField()),
        b=Cast("title", output_field=TextField()),
        c=Cast("id", FloatField()),
        d=Cast(F("id") + 1, BigIntegerField()),
        e=Cast(Value("3"), IntegerField()),
        f=Cast("published", IntegerField()),
    ),
    "cast filter": lambda: posts().annotate(x=Cast("id", TextField())).filter(x__startswith="1", x__in=["1", "2"]),
    "cast in a function": lambda: posts().annotate(x=Coalesce(Cast(flag(), FloatField()), 1.5)).filter(x__gt=0),
    "decimal": lambda: posts().annotate(x=Coalesce(NullIf("id", 1), Value(Decimal("1.5")), output_field=FloatField())),
}

GROUPS = {
    "sum of cast": lambda: posts().order_by().values("author_id").annotate(n=Sum(Cast("id", FloatField()))),
    "sum of case": lambda: posts().order_by().values("author_id").annotate(n=Sum(flag())),
    "count of case": lambda: (
        posts().order_by().values("author_id").annotate(n=Count(Case(When(published=True, then=1))))
    ),
    "sum of coalesce": lambda: posts().order_by().values("author_id").annotate(n=Sum(Coalesce("id", 0))),
    "max of lower": lambda: posts().order_by().values("published").annotate(n=Max(Lower("title"))),
    "having": lambda: posts().order_by().values("author_id").annotate(n=Sum(flag())).filter(n__gt=0),
    "function key": lambda: posts().order_by().annotate(k=Lower("title")).values("k").annotate(n=Count("id")),
    "joined key": lambda: posts().order_by().annotate(k=Lower("author__name")).values("k").annotate(n=Count("id")),
    "case key": lambda: posts().order_by().annotate(k=flag()).values("k").annotate(n=Count("id")),
    "ordered key": lambda: posts().annotate(k=Lower("title")).values("k").annotate(n=Count("id")).order_by("k"),
    "aggregate filter": lambda: (
        posts().order_by().values("author_id").annotate(n=Count("id", filter=Q(Q(published=True) | Q(id=1))))
    ),
    "rows": lambda: authors().annotate(n=Sum(Case(When(posts__published=True, then=1), default=0))),
}
SHAPES = {**{f"case {k}": v for k, v in CASES.items()}, **{f"function {k}": v for k, v in FUNCTIONS.items()}}


@contextmanager
def own_lookup(owner, lookup):
    """Register a lookup. Then restore the registry, because Django removes a built-in lookup of the same name."""
    before = vars(owner).get("class_lookups")
    before = None if before is None else dict(before)
    try:
        with register_lookup(owner, lookup):
            yield
    finally:
        if before is None:
            del owner.class_lookups
        else:
            owner.class_lookups.update(before)
        owner._clear_cached_class_lookups()


def is_plan(rows):
    return isinstance(rows._query, _orm_native._Pending)


@BINDINGS
@pytest.mark.parametrize("shapes", [CASES, FUNCTIONS], ids=["case", "function"])
def test_resolved_expression_sql(on_loop, shapes):
    check_sql([shape() for shape in shapes.values()])


def test_resolved_group_sql(on_loop):
    check_sql([shape() for shape in GROUPS.values()], ("all", "count"))


@BINDINGS
def test_fresh_expression_sql_and_replay(on_loop):
    shapes = {**SHAPES, **GROUPS}
    expected = {}
    for name, shape in shapes.items():
        terminals = ("all", "count") if name in GROUPS else ("all", "first", "last", "count", "exists")
        expected[name] = {terminal: django_sql(shape(), terminal) for terminal in terminals}
    queries = {name: shape().query for name, shape in shapes.items()}
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for name, shape in shapes.items():
            with django_calls() as calls:
                rows = shape()
                for terminal, (sql, params) in expected[name].items():
                    assert is_plan(rows), name
                    compiled = compile_rows(rows, terminal)
                    assert compiled is not None, (name, terminal)
                    assert compiled[:2] == (sql, params), (name, terminal)
                    assert [type(p) for p in compiled[1]] == [type(p) for p in params], (name, terminal)
            assert not calls, (name, calls)
            # The plan replays to the Query that Django itself builds.
            replayed, query = rows.query, queries[name]
            assert replayed.sql_with_params() == query.sql_with_params(), name
            if name not in GROUPS:
                assert replayed.annotations == query.annotations, name
            assert list(map(repr, replayed.annotations.values())) == list(map(repr, query.annotations.values())), name
            assert repr(replayed.where) == repr(query.where), name
            assert replayed.alias_refcount == query.alias_refcount, name
            assert replayed.group_by == query.group_by, name
        return {"ok": True}

    check(api)


def test_rows_match_django(on_loop, loop_selects):
    def plain(row):
        if isinstance(row, Author | BlogPost):
            return repr({key: value for key, value in vars(row).items() if key != "_state"})
        return repr(row)

    shapes = {**SHAPES, **GROUPS}
    prepared = {name: shape() for name, shape in shapes.items()}
    expected = {name: sorted(map(plain, shape())) for name, shape in shapes.items()}
    sizes = {name: shape().count() for name, shape in shapes.items()}
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for name, shape in shapes.items():
            # Read the prepared query twice. The first read can leave state on its annotations.
            for rows in (shape(), prepared[name].all(), prepared[name].all()):
                sent = len(loop_selects)
                assert sorted([plain(row) async for row in rows]) == expected[name], name
                assert len(loop_selects) == sent + 1, name
                assert await rows.all().acount() == sizes[name], name
        return {"ok": True}

    check(api)


def test_a_read_after_django_compiled_the_query_is_native(on_loop):
    prepared = {name: shape() for name, shape in {**SHAPES, **GROUPS}.items()}
    # Django leaves output fields, converters and hashes on the annotations.
    for rows in prepared.values():
        list(rows.all())
        list(rows.all())
        rows.count()
    check_sql(list(prepared.values()), ("all", "count"))


def test_a_plan_keeps_the_values_of_the_call(on_loop):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        ids = [1, 2]
        condition = Q(id__in=ids)
        case = Case(When(condition, then=Value("low")), default=Value("high"))
        rows = posts().annotate(level=case)
        assert is_plan(rows)
        ids.append(3)
        condition.children.append(("title", "missing"))
        case.default.value = "changed"
        want = ["low", "low", "high"]
        assert [row.level async for row in rows.all()] == want
        assert [row.level async for row in rows.annotate(back=MD5("title"))] == want
        return {"ok": True}

    check(api)


class Shout(Lower):
    def as_sql(self, compiler, connection, **extra):
        return super().as_sql(compiler, connection, function="UPPER", **extra)


class Low(Case):
    pass


def refused():
    """Return the shapes that Django must compile."""

    def own_value(*_):
        return "own"

    def own_sql(*_):
        return "'own'", []

    own = CharField(max_length=5)
    own.from_db_value = own_value
    amount = DecimalField(max_digits=5, decimal_places=1)
    amount.from_db_value = own_value
    changed = Lower("name")
    changed.as_sql = own_sql
    template = Lower("name")
    template.template = "LOWER(%(expressions)s) "
    return {
        "subclass of a function": authors().annotate(x=Shout("name")),
        "subclass of Case": authors().annotate(x=Low(When(pk=1, then=Value("a")), default=Value("b"))),
        "method of an instance": authors().annotate(x=changed),
        "attribute of an instance": authors().annotate(x=template),
        "extra context": authors().annotate(x=Lower("name", function="UPPER")),
        "converter of an output field": authors().annotate(x=Coalesce("name", Value("x"), output_field=own)),
        "cast to a slug": authors().annotate(x=Cast("name", SlugField())),
        "decimal with a converter": authors().annotate(x=Cast("id", amount)),
        "round to a column": posts().annotate(x=Round(Cast("id", FloatField()), Length("title"))),
        "operand": authors().annotate(x=Coalesce(MD5("name"), "name")),
        "hash": authors().annotate(x=MD5("name")),
        "trigonometric function": authors().annotate(x=Sin("id")),
        "condition with a function": posts().annotate(x=Case(When(title=Upper("title"), then=1), default=0)),
        "no condition left": posts().annotate(x=Case(When(id__in=[], then=1), default=0)),
    }


def test_other_expressions_stay_with_django(on_loop):
    names = list(refused())
    prepared = refused()
    expected = {name: sorted(repr(row.x) for row in rows.all()) for name, rows in refused().items()}
    api = BoltAPI()

    @api.get("/read")
    async def read():
        fresh = refused()
        for name in names:
            assert _orm_native.filtered_plan(prepared[name].all(), "all") is None, name
            for rows in (fresh[name], prepared[name].all()):
                assert sorted([repr(row.x) async for row in rows]) == expected[name], name
        return {"ok": True}

    check(api)


def test_a_changed_class_stays_with_django(on_loop, monkeypatch):
    lower = authors().annotate(x=Lower("name"))
    case = posts().annotate(x=flag())
    api = BoltAPI()

    @api.get("/read")
    async def read():
        def native(rows):
            return _orm_native.filtered_plan(rows.all(), "all") is not None

        def sql(*args):
            return "7", []

        changes = [
            (Lower, "function", "UPPER"),
            (Lower, "as_sql", sql),
            (Lower, "output_field", CharField()),
            (Case, "template", "CASE %(cases)s ELSE 7 END"),
            (Case, "convert_value", sql),
            (When, "template", "WHEN %(condition)s THEN 7"),
            (When, "as_sql", sql),
        ]
        for owner, name, value in changes:
            fresh, prepared = (
                ((lambda: authors().annotate(x=Lower("name"))), lower)
                if owner is Lower
                else ((lambda: posts().annotate(x=flag())), case)
            )
            plan = fresh()
            assert is_plan(plan) and native(prepared)
            with monkeypatch.context() as patch:
                patch.setattr(owner, name, value, raising=False)
                assert not native(prepared), (owner, name)
                assert not is_plan(fresh()), (owner, name)
                # A plan from before the change also leaves the read to Django.
                assert compile_rows(plan.all()) is None, (owner, name)
            assert native(prepared) and is_plan(fresh())
        return {"ok": True}

    check(api)


def test_a_cast_uses_the_type_names_of_the_backend(on_loop, monkeypatch):
    prepared = posts().annotate(x=Cast("id", FloatField()))
    api = BoltAPI()

    @api.get("/read")
    async def read():
        connection = connections[pg.ALIAS]
        assert compile_rows(prepared.all()) is not None
        with monkeypatch.context() as patch:
            patch.setitem(connection.data_types, "FloatField", "real")
            assert compile_rows(prepared.all()) is None
            assert compile_rows(posts().annotate(x=Cast("id", FloatField()))) is None
        with monkeypatch.context() as patch:
            patch.setattr(FloatField, "db_type", FloatField.get_internal_type)
            assert compile_rows(prepared.all()) is None
        assert compile_rows(prepared.all()) is not None
        return {"ok": True}

    check(api)


def test_registered_lookups_of_the_output_field(on_loop):
    class Same(Exact):
        lookup_name = "exact"

        def as_sql(self, compiler, connection):
            sql, params = super().as_sql(compiler, connection)
            return f"({sql} OR TRUE)", params

    class Shape(Transform):
        lookup_name = "shape"
        function = "REVERSE"

    prepared = authors().annotate(x=Lower("name"))
    api = BoltAPI()

    @api.get("/read")
    async def read():
        def rows():
            return authors().annotate(x=Lower("name")).filter(x="ada")

        def sizes():
            return authors().annotate(x=Length("name")).filter(x=3)

        # A Transform reads its own lookups before those of its output field.
        for field, shape in ((CharField, rows), (Lower, rows), (IntegerField, sizes)):
            want = [row.pk async for row in shape().order_by("pk")]
            assert want != [row.pk async for row in authors().order_by("pk")]
            with own_lookup(field, Same):
                assert [row.pk async for row in shape().order_by("pk")] == [
                    row.pk async for row in authors().order_by("pk")
                ], field
            assert [row.pk async for row in shape().order_by("pk")] == want
        assert _orm_native.filtered_plan(prepared.all(), "all") is not None
        with own_lookup(CharField, Shape):
            assert [row.name async for row in authors().annotate(x=Lower("name")).filter(x__shape="ada")] == ["Ada"]
        return {"ok": True}

    check(api)


def test_a_function_is_native_after_it_loses_its_own_lookup(on_loop):
    """Django leaves an empty registry on the class."""

    class Same(Exact):
        lookup_name = "same"

    rows = authors().annotate(x=Lower("name")).filter(x="ada")
    with register_lookup(Lower, Same):
        assert compile_rows(rows) is None
    assert vars(Lower)["class_lookups"] == {}
    check_sql([rows])


def test_an_explicit_output_field_needs_no_inferred_type(on_loop):
    """Django cannot infer a type for these operands, but it does not try."""

    def shapes():
        mixed = F("id") + 0.5 + Decimal("1.5")
        total = CombinedExpression(F("id") + 0.5, "+", Value(Decimal("1.5")), output_field=FloatField())
        return [
            posts().values("author_id").annotate(x=Sum(mixed, output_field=FloatField())).order_by("author_id"),
            posts().annotate(x=Avg(mixed, output_field=FloatField())).order_by("id"),
            posts().annotate(x=total).order_by("id"),
            posts().annotate(x=Sum(total, output_field=FloatField())).order_by("id"),
            posts().annotate(x=Abs(total, output_field=FloatField())).order_by("id"),
        ]

    def values(rows):
        return [row["x"] if type(row) is dict else row.x for row in rows]

    prepared = shapes()
    expected = [values(rows.all()) for rows in prepared]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for i, (new, old, want) in enumerate(zip(shapes(), prepared, expected, strict=True)):
            # The first read fills the caches of the expression.
            for rows in (new, old, old):
                assert values([row async for row in rows.all()]) == want, i
        return {"ok": True}

    check(api)


def test_errors_come_from_django(on_loop):
    def shapes():
        return [
            lambda: authors().annotate(x=Coalesce("name", "id")).filter(x="a"),
            lambda: posts().annotate(x=Case(When(id=1, then="title"), default="id")).filter(x=1),
            lambda: authors().annotate(x=Lower("missing")),
            lambda: posts().annotate(x=Case(When(missing=1, then=1), default=0)),
            lambda: authors().annotate(x=Lower("name")).filter(x__missing=1),
        ]

    expected = []
    for shape in shapes():
        with pytest.raises(FieldError) as error:
            list(shape())
        expected.append(str(error.value))
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for shape, message in zip(shapes(), expected, strict=True):
            with pytest.raises(FieldError) as error:
                [row async for row in shape()]
            assert str(error.value) == message
        return {"ok": True}

    check(api)


def test_a_condition_changes_the_join_of_an_earlier_filter(on_loop):
    """Django makes the join of a condition an outer join again. A later filter needs an inner join."""

    def shapes():
        rows = authors().filter(posts__id__gt=0)
        first = Q(posts__published=True)
        return [
            rows.annotate(n=Count("posts", filter=first)),
            rows.annotate(n=Count("posts", filter=first | Q(name="Ada"))),
            rows.annotate(n=Count("posts", filter=Q(posts__title__isnull=True))),
            rows.annotate(n=Count("posts", filter=first)).filter(posts__title="Lanes"),
            rows.annotate(n=Case(When(first, then=1), default=0)).order_by("n"),
            authors().annotate(n=Case(When(~Q(posts__title="Lanes"), then=1), default=0)),
            authors().annotate(n=Count("posts", filter=~Q(posts__title="Lanes"))),
            posts().annotate(n=Case(When(~Q(author__name="Ada"), then=1), default=0)),
        ]

    expected = [(django_sql(rows, "all"), sorted(row.n for row in rows)) for rows in shapes()]
    # An inner join needs no null test, but the condition was compiled for an outer join.
    changed = authors().filter(posts__id__gt=0).annotate(n=Count("posts", filter=~Q(posts__title="Lanes")))
    changed_sql = changed.query.sql_with_params()
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for rows, (want, values) in zip(shapes(), expected, strict=True):
            assert is_plan(rows), want
            compiled = compile_rows(rows)
            assert compiled is not None and compiled[:2] == want
            assert sorted([row.n async for row in rows]) == values
        rows = authors().filter(posts__id__gt=0).annotate(n=Count("posts", filter=~Q(posts__title="Lanes")))
        assert not is_plan(rows)
        assert rows.query.sql_with_params() == changed_sql
        return {"ok": True}

    check(api)


@isolate_apps("tests")
def test_a_grouped_query_keeps_the_joins_of_the_default_ordering(on_loop):
    """Django resolves Meta.ordering before it drops the order of a group."""

    class Shelf(models.Model):
        label = models.CharField(max_length=20)

        class Meta:
            app_label = "tests"

    class Volume(models.Model):
        shelf = models.ForeignKey(Shelf, on_delete=models.CASCADE)
        title = models.CharField(max_length=20)

        class Meta:
            app_label = "tests"
            ordering = ["shelf__label", "id"]

    def shapes():
        rows = Volume.objects.using(pg.ALIAS)
        return [
            rows.values("shelf_id").annotate(n=Count("id")),
            rows.values("shelf_id").annotate(n=Max(Lower("title")))[:2],
            rows.values("shelf_id").annotate(n=Count("id")).order_by(),
        ]

    expected = [django_sql(rows, "all") for rows in shapes()]
    assert ["INNER JOIN" in sql for sql, _ in expected] == [True, True, False]
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for rows, want in zip(shapes(), expected, strict=True):
            compiled = compile_rows(rows)
            assert compiled is not None and compiled[:2] == want
        return {"ok": True}

    check(api)


def test_an_update_leaves_functions_to_django(on_loop):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        rows = authors().filter(pk=1)
        name = (await rows.aget()).name
        assert await rows.aupdate(name=Upper("name")) == 1
        assert (await rows.aget()).name == name.upper()
        assert await rows.aupdate(name=Case(When(pk=1, then=Value(name)), default="name")) == 1
        assert (await rows.aget()).name == name
        return {"ok": True}

    check(api)
