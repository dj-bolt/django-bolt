"""A prebuilt query keeps its plan only while Django would send the same statement."""

from __future__ import annotations

import copy
import gc
import threading
import weakref
from contextlib import nullcontext, suppress
from datetime import UTC, date, datetime, timedelta, timezone
from types import FunctionType
from zoneinfo import ZoneInfo

import django
import pytest
from asgiref.sync import sync_to_async
from django.contrib.postgres.aggregates import ArrayAgg
from django.core.exceptions import FieldDoesNotExist
from django.db import connections
from django.db.models import (
    BooleanField,
    CharField,
    Count,
    DecimalField,
    Exists,
    ExpressionWrapper,
    F,
    Field,
    FloatField,
    IntegerField,
    Max,
    OrderBy,
    OuterRef,
    Q,
    QuerySet,
    RowRange,
    StdDev,
    Subquery,
    Sum,
    Value,
    Variance,
    Window,
)
from django.db.models.expressions import (
    Col,
    CombinedExpression,
    DurationExpression,
    ExpressionList,
    TemporalSubtraction,
)
from django.db.models.fields.reverse_related import ForeignObjectRel
from django.db.models.functions import (
    Cast,
    Concat,
    DenseRank,
    ExtractDay,
    ExtractMonth,
    ExtractYear,
    Lag,
    Left,
    Lower,
    Mod,
    Now,
    Rank,
    Trunc,
    TruncDate,
    TruncMonth,
)
from django.db.models.lookups import Exact, GreaterThan, IRegex, Lookup, Regex, YearGte
from django.db.models.sql.constants import LOUTER
from django.db.models.sql.datastructures import BaseTable, Join
from django.db.models.sql.query import Query
from django.db.models.sql.where import WhereNode
from django.test import override_settings
from django.test.utils import register_lookup
from django.utils import timezone as active

from django_bolt import BoltAPI, _orm_native, _orm_reuse
from tests.test_models import Author, BlogPost, Comment

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check
from .test_loop_private_lowering import TERMINALS, compile_rows, django_sql

if django.VERSION >= (6, 0):
    from django.db.models import StringAgg

    TEXT = Value
else:
    from django.contrib.postgres.aggregates import StringAgg

    TEXT = str

pytestmark = pytest.mark.postgres
on_loop = pg.on_loop
TOKYO = ZoneInfo("Asia/Tokyo")
NOON = datetime(2020, 1, 31, 12, tzinfo=UTC)


def _authors():
    return Author.objects.using(pg.ALIAS)


def _posts():
    return BlogPost.objects.using(pg.ALIAS).order_by("id")


def _written():
    return BlogPost.objects.filter(author=OuterRef("pk"))


def _filtered():
    return _authors().filter(name__gte="A", pk__in=[1, 2])


def _scored():
    return _authors().filter(pk__gt=0).annotate(score=F("pk") + 1)


def _marked():
    return _authors().filter(pk__gt=0).annotate(marker=Value(3))


def _named():
    return _authors().filter(pk__gt=0).annotate(low=Lower("name")).values("low", "id")


def _grouped():
    rows = _posts().filter(pk__gt=0).order_by().values("author_id")
    return rows.annotate(size=Count("id"), last=Max("title")).order_by("author_id")


def _joined():
    return _posts().filter(author__name__in=["Ada", "Bob"], published=True)


def _related():
    return Comment.objects.using(pg.ALIAS).filter(pk__gt=0).select_related("post__author").order_by("id")


def _operand():
    return _authors().filter(Exists(_written().filter(published=True)))


def _selected():
    latest = Subquery(_written().order_by("-id").values("title")[:1])
    return _authors().filter(pk__gt=0).annotate(latest=latest, has=Exists(_written()))


def _dated():
    rows = _authors().annotate(month=TruncMonth("created_at"), day=ExtractDay("created_at", tzinfo=TOKYO))
    return rows.annotate(on=TruncDate("created_at"), noon=Value(NOON)).filter(month__gte=NOON).order_by("id")


def _timed():
    week = Trunc("created_at", "week", tzinfo=timezone(timedelta(hours=-3)))
    rows = _posts().annotate(age=F("updated_at") - F("created_at"), due=F("created_at") + timedelta(days=1), week=week)
    return rows.annotate(now=Now()).filter(due__gt=NOON)


def _worded():
    label = Concat("name", Value(" "), "email", output_field=CharField())
    rows = _authors().annotate(label=label, code=Cast("pk", CharField(max_length=4)), start=Left("name", 2))
    return rows.filter(label__contains="a").order_by("label")


def _wrapped():
    half = ExpressionWrapper(F("pk") * 1.5, output_field=FloatField())
    late = ExpressionWrapper(Q(name__gt="B"), output_field=BooleanField())
    cost = Cast("pk", DecimalField(max_digits=8, decimal_places=2))
    return _authors().annotate(half=half, late=late, cost=cost, rest=Mod("pk", 3)).filter(half__gt=1)


def _sorted():
    return _authors().filter(pk__gt=0).order_by(F("name").desc(nulls_last=True), Lower("email"), "id")


def _yearly():
    rows = _authors().filter(created_at__year__gte=2020, created_at__date__gt=NOON.date())
    return rows.filter(name__regex="^[AB]").annotate(year=ExtractYear("created_at")).order_by("id")


def _either():
    rows = _posts().filter(Q(published=True) ^ Q(title__iregex="a"), tags__name__in=["a", "b"])
    return rows.only("title", "author__name").select_related("author")


def _spread():
    rows = _posts().order_by().values("author_id").annotate(spread=StdDev("id"), sample=Variance("id", sample=True))
    rows = rows.annotate(titles=StringAgg("title", TEXT(", "), order_by="-id"), ids=ArrayAgg("id", distinct=True))
    return rows.filter(spread__gte=0).order_by("author_id")


def _windowed():
    frame = RowRange(start=-1, end=0)
    total = Window(Sum("id"), partition_by="author", order_by=F("id").desc(), frame=frame)
    return _posts().annotate(total=total, last=Window(Lag("title", 2), order_by="id"), rank=Window(Rank()))


SHAPES = [_filtered, _scored, _marked, _named, _grouped, _joined, _related, _operand, _selected]
SHAPES += [_dated, _timed, _worded, _wrapped, _sorted, _yearly, _either, _spread, _windowed]


def _leaf(query, index=0):
    return query.where.children[index]


def _set(path, value):
    """Return an edit of one attribute. ``path`` finds its owner."""
    owner, name = path

    def edit(query):
        assert vars(owner(query)).get(name) != value
        setattr(owner(query), name, value)

    return edit


def _whole(query):
    return query


def _where(query):
    return query.where


def _score(query):
    return query.annotations["score"]


def _inner(query):
    """Django compares the condition with True."""
    return getattr(_leaf(query), "lhs", _leaf(query)).query


def _latest(query):
    latest = query.annotations["latest"]
    return getattr(latest, "query", latest)


def _separator(query):
    delimiter = query.annotations["titles"].source_expressions[1]
    return delimiter if type(delimiter) is Value else delimiter.source_expressions[0]


def _order_of_titles(query):
    return query.annotations["titles"].order_by.source_expressions[0]


EDITS = {
    "rhs": (_filtered, _set((_leaf, "rhs"), "B")),
    "lookup class": (_filtered, lambda q: q.where.children.__setitem__(0, GreaterThan(_leaf(q).lhs, "A"))),
    "lhs": (_filtered, lambda q: setattr(_leaf(q), "lhs", Author._meta.get_field("email").cached_col)),
    "list of a lookup": (_filtered, lambda q: _leaf(q, 1).rhs.append(3)),
    "item of a list": (_filtered, lambda q: _leaf(q, 1).rhs.__setitem__(0, 3)),
    "new leaf": (_filtered, lambda q: q.where.children.append(_leaf(_authors().filter(email="x").query))),
    "lost leaf": (_filtered, lambda q: q.where.children.pop()),
    "order of leaves": (_filtered, lambda q: q.where.children.reverse()),
    "negated": (_filtered, _set((_where, "negated"), True)),
    "connector": (_filtered, _set((_where, "connector"), "OR")),
    "where": (_filtered, lambda q: setattr(q, "where", WhereNode([_leaf(q, 1)]))),
    "order_by": (_filtered, _set((_whole, "order_by"), ("-name",))),
    "low_mark": (_filtered, _set((_whole, "low_mark"), 1)),
    "high_mark": (_filtered, _set((_whole, "high_mark"), 1)),
    "distinct": (_filtered, _set((_whole, "distinct"), True)),
    "select_for_update": (_filtered, _set((_whole, "select_for_update"), True)),
    "deferred_loading": (_filtered, _set((_whole, "deferred_loading"), (frozenset({"name"}), False))),
    "number": (_scored, _set((lambda q: _score(q).rhs, "value"), 5)),
    "operator": (_scored, _set((_score, "connector"), "-")),
    "operand": (_scored, lambda q: setattr(_score(q), "rhs", Value(9, output_field=IntegerField()))),
    "annotation": (_scored, lambda q: q.annotations.__setitem__("score", Value(4))),
    "new annotation": (_scored, lambda q: q.annotations.__setitem__("other", Value(4))),
    "annotation_select_mask": (_scored, _set((_whole, "annotation_select_mask"), frozenset())),
    "marker": (_marked, _set((lambda q: q.annotations["marker"], "value"), 4)),
    "argument of a function": (
        _named,
        lambda q: q.annotations["low"].set_source_expressions([Col("django_bolt_author", _leaf(q).lhs.target)]),
    ),
    "time zone": (_dated, _set((lambda q: q.annotations["day"], "tzinfo"), ZoneInfo("America/Lima"))),
    "lost time zone": (_dated, _set((lambda q: q.annotations["day"], "tzinfo"), None)),
    "date": (_dated, _set((lambda q: q.annotations["noon"], "value"), NOON + timedelta(days=1))),
    "date of a lookup": (_dated, _set((_leaf, "rhs"), NOON + timedelta(hours=1))),
    "unit": (_timed, _set((lambda q: q.annotations["week"], "kind"), "month")),
    "duration": (_timed, _set((lambda q: q.annotations["due"].rhs, "value"), timedelta(days=2))),
    "text of a function": (
        _worded,
        lambda q: setattr(
            q.annotations["label"].source_expressions[0].source_expressions[1].source_expressions[0], "value", "-"
        ),
    ),
    "size of a type": (_worded, _set((lambda q: q.annotations["code"].output_field, "max_length"), 9)),
    "scale of a type": (_wrapped, _set((lambda q: q.annotations["cost"].output_field, "decimal_places"), 1)),
    "content of a wrapper": (_wrapped, lambda q: setattr(q.annotations["half"], "expression", Value(2.5))),
    "condition of a wrapper": (_wrapped, _set((lambda q: q.annotations["late"].expression, "negated"), True)),
    "direction": (_sorted, _set((lambda q: q.order_by[0], "descending"), False)),
    "place of the nulls": (_sorted, _set((lambda q: q.order_by[0], "nulls_last"), None)),
    "column of ORDER BY": (_sorted, _set((lambda q: q.order_by[0].expression, "name"), "email")),
    "column of a function in ORDER BY": (
        _sorted,
        lambda q: q.order_by[1].source_expressions.__setitem__(0, F("name")),
    ),
    "year": (_yearly, _set((_leaf, "rhs"), 2021)),
    "date of a transform": (_yearly, _set((lambda q: _leaf(q, 1), "rhs"), date(2021, 1, 1))),
    "pattern": (_yearly, _set((lambda q: _leaf(q, 2), "rhs"), "^C")),
    "exclusive or": (_either, _set((_leaf, "connector"), "OR")),
    "table between two models": (
        _either,
        _set((lambda q: q.alias_map["django_bolt_blogpost_tags"], "join_type"), LOUTER),
    ),
    "columns of a relation": (_either, _set((_whole, "deferred_loading"), (frozenset({"title", "author"}), False))),
    "function of a spread": (_spread, _set((lambda q: q.annotations["spread"], "function"), "STDDEV_SAMP")),
    "separator": (_spread, lambda q: setattr(_separator(q), "value", "-")),
    "order in an aggregate": (_spread, lambda q: setattr(_order_of_titles(q), "descending", False)),
    "distinct list": (_spread, _set((lambda q: q.annotations["ids"], "distinct"), False)),
    "value of HAVING": (_spread, _set((_leaf, "rhs"), 1.5)),
    "end of a frame": (_windowed, _set((lambda q: q.annotations["total"].frame.end, "value"), 1)),
    "order of a window": (
        _windowed,
        _set((lambda q: q.annotations["total"].order_by.source_expressions[0], "descending"), False),
    ),
    "partition of a window": (_windowed, _set((lambda q: q.annotations["total"], "partition_by"), None)),
    "offset in a window": (
        _windowed,
        _set((lambda q: q.annotations["last"].source_expression.source_expressions[1], "value"), 3),
    ),
    "function of a window": (
        _windowed,
        lambda q: setattr(q.annotations["rank"], "source_expression", DenseRank()),
    ),
    "columns": (_named, lambda q: q.set_values(["email"])),
    "group_by": (_grouped, lambda q: setattr(q, "group_by", (*q.group_by, _leaf(q).lhs))),
    "distinct aggregate": (_grouped, _set((lambda q: q.annotations["size"], "distinct"), True)),
    "join type": (_joined, _set((lambda q: q.alias_map["django_bolt_author"], "join_type"), LOUTER)),
    "alias_refcount": (_joined, lambda q: q.alias_refcount.__setitem__("django_bolt_author", 0)),
    "alias_map": (
        _joined,
        lambda q: q.alias_map.__setitem__("django_bolt_author", q.alias_map["django_bolt_author"].demote().promote()),
    ),
    "nested select_related": (_related, lambda q: q.select_related["post"].pop("author")),
    "select_related": (_related, _set((_whole, "select_related"), False)),
    "leaf of a subquery": (_operand, _set((lambda q: _leaf(_inner(q), 1), "rhs"), False)),
    "condition of a subquery": (_operand, _set((lambda q: _inner(q).where, "negated"), True)),
    "limit of a subquery": (_operand, _set((_inner, "high_mark"), 2)),
    "order of a selected subquery": (_selected, _set((_latest, "order_by"), ("id",))),
    "column of a selected subquery": (
        _selected,
        lambda q: setattr(_latest(q), "select", (Col("U0", BlogPost._meta.get_field("content")),)),
    ),
}


def _outcome(call, *args):
    try:
        sql, params = call(*args)[:2]
    except Exception as error:
        return type(error)
    # An adapter can wrap an int.
    return sql, [(type(p), p) for p in params]


def _native(rows, terminal="all"):
    compiled = compile_rows(rows, terminal)
    return None if compiled is None else _outcome(lambda: compiled)


def _django(rows, terminal="all"):
    return _outcome(django_sql, rows, terminal)


def _warm(rows, terminal="all", copies=True):
    """Read until the plan is reused."""
    read = rows.all if copies else lambda: rows
    for _ in range(4):
        first = _orm_native.filtered_plan(read(), terminal)
    assert first is not None
    assert _orm_native.filtered_plan(read(), terminal) is first
    return first


def _run(step):
    api = BoltAPI()

    @api.get("/read")
    async def read():
        # A query of an earlier test can use the place of a new one.
        _orm_reuse.clear()
        await step()
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("target", ["parent", "same object", "clone"])
@pytest.mark.parametrize("name", EDITS)
def test_a_read_sees_each_edit(on_loop, name, target):
    shape, edit = EDITS[name]
    rows = shape()

    async def step():
        plan = _warm(rows, copies=target != "same object")
        before = _django(rows.all())
        assert _native(rows.all()) == before
        # Django compiles an edited clone, and the edit comes between the clone and the read.
        edited = rows.all() if target == "clone" else rows
        edit(edited.query)
        view = edited.all if target == "parent" else lambda: edited
        # The first edited read must not see the old plan. The others can reuse a new one.
        for _ in range(4):
            assert _orm_native.filtered_plan(view(), "all") is not plan
            assert _native(view()) in (None, _django(edited.all()))
        # Some edits reach an object that both queries share.
        assert _native(rows.all()) in (None, _django(rows.all()))
        if name != "alias_map":
            assert _django(edited.all()) != before

    _run(step)


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_edited_queries_return_django_rows(on_loop):
    names = ["rhs", "item of a list", "negated", "low_mark", "number", "marker", "distinct aggregate"]
    names += ["leaf of a subquery", "order of a selected subquery", "join type", "order_by"]
    prepared = [(EDITS[name][0](), EDITS[name][1]) for name in names]

    async def step():
        for name, (rows, edit) in zip(names, prepared, strict=True):
            for _ in range(4):
                assert [row async for row in rows.all()] == await sync_to_async(list)(rows.all()), name
            edit(rows.query)
            for _ in range(3):
                assert [row async for row in rows.all()] == await sync_to_async(list)(rows.all()), name
                assert await rows.all().acount() == await sync_to_async(rows.all().count)(), name
                assert await rows.all().aexists() == await sync_to_async(rows.all().exists)(), name

    _run(step)


@pytest.mark.parametrize("shape", SHAPES)
def test_each_terminal_reuses_its_own_plan(on_loop, shape):
    rows = shape()

    async def step():
        # The database of the test has no table for comments, and count() runs its query.
        terminals = [t for t in TERMINALS if t != "count" or shape is not _related]
        if shape is _grouped:
            terminals = ["all", "count", "exists"]
        # Django's compiler leaves caches in the objects that all clones share. Thus it is first.
        expected = [await sync_to_async(_django)(rows.all(), terminal) for terminal in terminals]
        plans = [_warm(rows, terminal) for terminal in terminals]
        for terminal, plan, statement in zip(terminals, plans, expected, strict=True):
            assert _orm_native.filtered_plan(rows.all(), terminal) is plan
            assert _native(rows.all(), terminal) == statement

    _run(step)


def test_the_first_read_of_a_subquery_annotation_uses_the_resolved_compiler(on_loop):
    """Its inspection costs more than its compilation, until a second read can reuse the plan."""
    rows = _selected()

    async def step():
        assert _orm_native.filtered_plan(rows.all(), "exists") is None
        assert _orm_native.filtered_plan(rows.all(), "exists") is not None
        assert await rows.aexists()

    _run(step)


def _walk(root):
    """Return each object that one can change below a query, once, with its path."""
    found, seen, left = [], set(), [(root, "query")]
    while left:
        value, path = left.pop()
        if id(value) in seen or isinstance(value, (type, FunctionType, QuerySet, str)):
            continue
        seen.add(id(value))
        if isinstance(value, (tuple, set, frozenset)):
            parts = list(enumerate(value))
        elif type(value) in (dict, list):
            parts = list(value.items() if type(value) is dict else enumerate(value))
        elif hasattr(value, "__dict__"):
            # A field leads to all models. The original arguments of a lookup have no effect.
            field = isinstance(value, (Field, ForeignObjectRel))
            parts = [
                (name, part)
                for name, part in vars(value).items()
                if not (field or (name == "_constructor_args" and isinstance(value, (Lookup, Exists, Subquery))))
            ]
        else:
            continue
        if not isinstance(value, tuple):
            found.append((value, path))
        left += [(part, f"{path}.{name}") for name, part in parts]
    return found


def _others(value):
    """Return wrong or different values for one place."""
    if value is None:
        return [1, "x", (), True]
    if type(value) is bool:
        return [not value, None, int(value)]
    if type(value) in (int, float):
        return [value + 1, float(value) + 0.5, None]
    if type(value) is str:
        return [value + "x", None]
    if type(value) is tuple:
        return [(), None, value[:-1], (*value, *value[-1:]), value[::-1]]
    if type(value) in (dict, list, set):
        return [type(value)(), None]
    if type(value) in (datetime, timedelta):
        return [value + timedelta(days=1), None]
    if type(value) in (ZoneInfo, timezone):
        return [ZoneInfo("Europe/Paris"), timezone(timedelta(hours=1)), "x", None]
    if isinstance(value, (Field, FunctionType, type, BaseTable, Join)):
        return []
    return [None]


def _changes(owner):
    """Return (name, edit) for each small change of a container or an object."""
    if type(owner) in (set, frozenset):
        return [("add", lambda: owner.add("name")), ("clear", owner.clear)] if type(owner) is set else []
    if type(owner) is list:
        changes = [("append", lambda: owner.append(3)), ("clear", owner.clear), ("reverse", owner.reverse)]
        places, data = range(len(owner)), owner
    else:
        data = owner if type(owner) is dict else vars(owner)
        changes, places = [("new key", lambda: data.__setitem__("new", 1))], list(data)
    for place in places:
        changes += [
            (f"{place}={other!r}", lambda place=place, other=other: data.__setitem__(place, other))
            for other in _others(data[place])
        ]
        if data[place] is not None:
            changes.append((f"del {place}", lambda place=place: data.__delitem__(place)))
    return changes


def _saved(objects):
    states = [(value, copy.copy(value if type(value) in (dict, list, set) else vars(value))) for value in objects]

    def restore():
        for value, state in states:
            data = value if type(value) in (dict, list, set) else vars(value)
            data.clear()
            data.extend(state) if type(data) is list else data.update(state)

    return restore


@pytest.mark.parametrize("copies", [True, False])
@pytest.mark.parametrize("shape", SHAPES)
def test_a_reused_plan_is_the_result_of_a_full_inspection(on_loop, shape, copies):
    """Change every value that one can reach from the query, one at a time."""
    rows = shape()

    async def step():
        view = rows.all if copies else lambda: rows
        _django(rows.all())
        plan = _warm(rows, copies=copies)
        objects = [found for found in _walk(rows.query) if type(found[0]) is not frozenset]
        restore = _saved([value for value, _ in objects])
        seen = reused = 0
        for owner, path in objects:
            for name, change in _changes(owner):
                assert _orm_native.filtered_plan(view(), "all") is plan, (path, name)
                change()
                try:
                    with suppress(Exception):
                        reused += _orm_native.filtered_plan(view(), "all") is plan
                    # clone() reads some of these values too, and can fail.
                    results = [_outcome(lambda: compile_rows(view()) or ((), ())) for _ in range(3)]
                    full = _outcome(lambda: _inspected(view()) or ((), ()))
                    assert results == [full] * 3, (path, name)
                    expected = _outcome(lambda: django_sql(view(), "all"))
                    if full not in (((), []), expected):
                        # Django fails, or uses a derived value that this edit made wrong.
                        # A clone replaces a lost connector with AND, in a group that Django never builds.
                        lost = type(owner) is WhereNode and name == "connector=None"
                        # The inspection of a relation can fail for a field without its model.
                        lost = lost or (isinstance(owner, Field) and name.startswith("del ") and isinstance(full, type))
                        assert isinstance(expected, type) or _cache(name) or lost, (path, name, full, expected)
                    seen += 1
                finally:
                    restore()
        assert seen > 100 and reused < seen / 2

    _run(step)


def _cache(name):
    """Name the values that Django derives. An inspection derives them again, and does not read them."""
    return name.split("=")[0].removeprefix("del ") in (
        *("contains_aggregate", "_extra_select_cache", "subquery"),
        # The class has a value for this one. An inspection of a subquery needs its own.
        "select",
        # Two fields are never equal, except after this edit.
        "creation_counter",
    )


def _inspected(rows):
    """Compile with a full inspection, as each read did before the reuse."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(_orm_reuse, "read", lambda qs, terminal, build: build(qs, terminal, True))
        return compile_rows(rows)


def test_a_hook_that_changes_after_the_first_read_applies(on_loop, monkeypatch):
    """A class, a registered lookup, a field, a model or a setting can change without an edit of the query."""

    class Custom(Exact):
        def as_sql(self, compiler, connection):
            sql, params = super().as_sql(compiler, connection)
            return f"({sql})", params

    def wrapped(cls, name):
        original = getattr(cls, name)
        return cls, name, lambda self, *args, **kwargs: original(self, *args, **kwargs)

    name = Author._meta.get_field("name")
    named = _authors().filter(name="Ada")
    scored = _scored().filter(score__gt=1)
    grouped, low, operand, selected = _grouped(), _named(), _operand(), _selected()
    dated, timed, worded, wide = _dated(), _timed(), _worded(), _wrapped()
    halved = _authors().annotate(half=F("pk") * 1.5)
    ordered, yearly, either, spread, windowed = _sorted(), _yearly(), _either(), _spread(), _windowed()

    async def step():
        cases = [
            (named, wrapped(Exact, "as_sql")),
            (named, wrapped(WhereNode, "as_sql")),
            (named, wrapped(Col, "as_sql")),
            (named, wrapped(Query, "get_compiler")),
            (named, wrapped(type(name), "get_db_prep_value")),
            (named, (Author._meta, "db_table", "other")),
            (named, (Author._meta, "ordering", ["-name"])),
            (named, (name, "column", "other")),
            # All queries share this column.
            (named, (name.cached_col, "target", Author._meta.get_field("email"))),
            (named, (name.cached_col, "alias", "other")),
            (named, (name, "get_lookup", lambda _: Custom)),
            (scored, wrapped(CombinedExpression, "as_sql")),
            (scored, wrapped(Value, "as_sql")),
            (grouped, wrapped(Count, "as_sql")),
            (low, wrapped(Lower, "as_sql")),
            (operand, wrapped(Exists, "as_sql")),
            (operand, (Exists.output_field, "get_db_prep_value", lambda *_, **__: None)),
            (selected, wrapped(Subquery, "as_sql")),
            (selected, wrapped(Query, "get_group_by_cols")),
            (dated, wrapped(TruncMonth, "as_sql")),
            (dated, wrapped(TruncDate, "as_sql")),
            (dated, (TruncMonth, "kind", "year")),
            (dated, wrapped(ExtractDay, "get_tzname")),
            (dated, (ExtractDay, "lookup_name", "month")),
            (dated, (active, "_get_timezone_name", lambda *_: "Asia/Seoul")),
            (timed, wrapped(TemporalSubtraction, "as_sql")),
            (timed, wrapped(DurationExpression, "compile")),
            (timed, (Now, "template", "NOW()")),
            (worded, wrapped(Concat, "as_sql")),
            (worded, wrapped(Cast, "as_postgresql")),
            (worded, wrapped(Left, "as_sql")),
            (worded, wrapped(CharField, "cast_db_type")),
            (wide, wrapped(ExpressionWrapper, "as_sql")),
            (wide, (Mod, "function", "REM")),
            (halved, wrapped(FloatField, "get_prep_value")),
            (ordered, wrapped(OrderBy, "as_sql")),
            (yearly, wrapped(YearGte, "as_sql")),
            (yearly, wrapped(YearGte, "get_bound_params")),
            (yearly, wrapped(Regex, "as_sql")),
            (either, wrapped(IRegex, "get_rhs_op")),
            (either, (WhereNode, "conditional", False)),
            (either, (BlogPost._meta.get_field("tags").remote_field.through._meta, "db_table", "other")),
            (spread, wrapped(StdDev, "as_sql")),
            (spread, wrapped(Variance, "as_sql")),
            (spread, wrapped(StringAgg, "as_sql")),
            (spread, wrapped(ArrayAgg, "as_sql")),
            (spread, (ArrayAgg, "function", "OTHER")),
            (spread, wrapped(Lookup, "get_group_by_cols")),
            (windowed, wrapped(Window, "as_sql")),
            (windowed, wrapped(RowRange, "window_frame_start_end")),
            (windowed, wrapped(ExpressionList, "as_sql")),
            (windowed, (Rank, "function", "OTHER")),
        ]
        for rows, (owner, attribute, value) in cases:
            plan = _warm(rows)
            with monkeypatch.context() as patch:
                patch.setattr(owner, attribute, value, raising=False)
                for _ in range(3):
                    assert _orm_native.filtered_plan(rows.all(), "all") is not plan, attribute
                    assert _native(rows.all()) in (None, _django(rows.all())), attribute
            # The same state is valid again.
            assert _native(rows.all()) == _django(rows.all())
        plan = _warm(named)
        with register_lookup(type(name), Custom, lookup_name="exact"):
            assert _native(named.all()) in (None, _django(named.all()))
        with register_lookup(name, Custom, lookup_name="exact"):
            assert _native(named.all()) in (None, _django(named.all()))
        with override_settings(USE_TZ=False):
            assert _orm_native.filtered_plan(named.all(), "all") is not plan
        connection = connections[pg.ALIAS]
        for rows, owner, attribute, value in [
            (named, connection.ops, "quote_name", lambda name: name),
            (named, connection.features, "supports_order_by_nulls_modifier", False),
            (named, connection, "operators", {}),
            (dated, connection.ops, "datetime_trunc_sql", lambda *_: ("NOW()", ())),
            (dated, connection.ops, "datetime_extract_sql", lambda *_: ("1", ())),
            (dated, connection.ops, "_prepare_tzname_delta", lambda *_: "Asia/Seoul"),
            # All extractions share this field.
            (dated, ExtractDay.output_field, "get_lookup", lambda _: Custom),
            (yearly, connection.ops, "year_lookup_bounds_for_datetime_field", lambda *_, **__: [NOON, NOON]),
            (yearly, active, "make_aware", lambda value, *_: value.replace(tzinfo=TOKYO)),
            (either, connection.features, "supports_logical_xor", True),
            (either, connection.ops, "combine_expression", lambda *_: "1"),
            (windowed, connection.ops, "window_frame_rows_start_end", lambda *_: ("0", "1")),
            (windowed, connection.ops, "UNBOUNDED_PRECEDING", "x"),
            (worded, connection, "data_types", connection.data_types | {"CharField": "text"}),
        ]:
            _warm(rows)
            with monkeypatch.context() as patch:
                patch.setattr(owner, attribute, value, raising=False)
                assert _native(rows.all()) in (None, _django(rows.all())), attribute

        _warm(dated)
        with register_lookup(ExtractMonth, Custom, lookup_name="exact"):
            assert _native(dated.all()) in (None, _django(dated.all()))

    _run(step)


@pytest.mark.parametrize(
    "owner",
    [ExtractDay, ExtractDay.output_field, Rank.output_field],
    ids=["function", "field of a function", "field of a rank"],
)
def test_an_empty_registry_of_lookups_does_not_prevent_the_reuse(on_loop, owner):
    """Django leaves the registry when it removes the last lookup. A later lookup goes into the same object."""

    class Custom(Exact):
        pass

    name = "class_lookups" if isinstance(owner, type) else "instance_lookups"
    present = name in vars(owner)
    rank = Window(Rank(), order_by="name")
    earlier, later = (_authors().annotate(day=ExtractDay("created_at"), rank=rank) for _ in range(2))

    async def step():
        _warm(earlier)
        for rows in (earlier, later):
            with register_lookup(owner, Custom, lookup_name="exact"):
                assert _native(rows.all()) is None
                assert [row.day async for row in rows.all()] == [
                    row.day for row in await sync_to_async(list)(rows.all())
                ]
            assert vars(owner)[name] == {}
            _warm(rows)
            assert _native(rows.all()) == _django(rows.all())

    try:
        _run(step)
    finally:
        if not present:
            delattr(owner, name)


def test_a_reused_plan_follows_the_time_zone(on_loop):
    """Django reads the active time zone and the settings when it compiles the query."""
    monthly = _authors().values(month=TruncMonth("created_at"))
    shapes = [_dated(), _timed(), monthly.annotate(size=Count("id")).order_by("month")]
    shapes.append(_yearly())
    shapes.append(_posts().annotate(on=TruncDate("created_at")).values_list("on", flat=True))
    zones = ["Asia/Tokyo", "America/St_Johns", timezone(timedelta(hours=5, minutes=30))]
    states = [nullcontext, *(lambda zone=zone: active.override(zone) for zone in zones)]
    states += [lambda: override_settings(TIME_ZONE="America/Lima"), nullcontext]

    def values(rows):
        # Two equal dates can have different time zones. The time of the statement is always new.
        rows = [{**vars(row), "now": None, "_state": None} if hasattr(row, "_state") else row for row in rows]
        return list(map(repr, rows))

    async def step():
        for number, rows in enumerate(shapes):
            for terminal in ("all", "exists"):
                # Django's compiler leaves caches in the objects that all clones share. Thus it is first.
                _django(rows.all(), terminal)
                await sync_to_async(list)(rows.all())
                plan, seen = _warm(rows, terminal), set()
                for state in states:
                    with state():
                        assert _orm_native.filtered_plan(rows.all(), terminal) is plan
                        for _ in range(2):
                            assert _native(rows.all(), terminal) == _django(rows.all(), terminal)
                        seen.add(repr(_django(rows.all(), terminal)))
                        if terminal == "all":
                            assert values([row async for row in rows.all()]) == values(
                                await sync_to_async(list)(rows.all())
                            )
                # The second query has an explicit time zone.
                if terminal == "all" and number != 1:
                    assert len(seen) == len(states) - 1
                with override_settings(USE_TZ=False):
                    for _ in range(3):
                        assert _orm_native.filtered_plan(rows.all(), terminal) is not plan
                        assert _native(rows.all(), terminal) in (None, _django(rows.all(), terminal))
                assert _native(rows.all(), terminal) == _django(rows.all(), terminal)

    _run(step)


@pytest.mark.parametrize("name", ["get_current_timezone", "get_current_timezone_name", "_get_timezone_name"])
def test_a_replaced_time_zone_function_applies(on_loop, monkeypatch, name):
    """An application can replace each function that Django uses to name the active time zone."""
    zone = TOKYO if name == "get_current_timezone" else "Asia/Tokyo"

    def shape():
        return _authors().annotate(month=TruncMonth("created_at"), day=ExtractDay("created_at"))

    prebuilt, reused = shape(), shape()

    async def step():
        _warm(reused)
        before = _django(reused.all())
        with monkeypatch.context() as patch:
            patch.setattr(active, name, lambda *_: zone)
            expected = _django(shape())
            assert expected != before
            for rows in (shape(), prebuilt, reused):
                for _ in range(4):
                    # None is a read that Django compiles.
                    assert _native(rows.all()) in (None, expected)
                assert await sync_to_async(list)(rows.all()) == [row async for row in rows.all()]
                assert [row.day async for row in rows.all()] == [
                    row.day for row in await sync_to_async(list)(rows.all())
                ]
        assert _native(reused.all()) == _django(reused.all()) == before

    _run(step)


def test_a_plan_without_time_zone_support_ends_with_the_setting(on_loop):
    """The rows of this query have no date that depends on the setting."""
    rows = _authors().annotate(month=TruncMonth(Value(date(2020, 1, 31))), now=Now())

    async def step():
        for use_tz in (True, False, True, False):
            with override_settings(USE_TZ=use_tz):
                _warm(rows)
                assert _native(rows.all()) == _django(rows.all())

    _run(step)


def test_a_field_of_a_related_model_that_goes_away_applies(on_loop):
    """Django checks the names of only() for each statement, also if it selects no column."""
    rows = _posts().filter(pk__gt=0).only("author__name")
    options = Author._meta
    fields = options.local_fields
    django = sync_to_async(_django)

    async def step():
        for terminal in ("count", "exists"):
            _warm(rows, terminal)
            try:
                options.local_fields = [field for field in fields if field.name != "name"]
                options._expire_cache()
                assert await django(rows.all(), terminal) is FieldDoesNotExist
                assert _native(rows.all(), terminal) is None
            finally:
                options.local_fields = fields
                options._expire_cache()
            assert _native(rows.all(), terminal) == await django(rows.all(), terminal)

    _run(step)


def test_an_unknown_class_prevents_the_reuse(on_loop):
    class Number(int):
        pass

    odd = _scored(), _filtered(), _filtered()
    odd[0].query.annotations["score"].rhs.value = Number(1)
    odd[1].query.where.children[0].rhs = Number(1)
    odd[2].query.where.children[0].note = object()

    async def step():
        for rows in odd:
            plans = [_orm_native.filtered_plan(rows.all(), "all") for _ in range(4)]
            assert all(plan is None or plan is not plans[0] for plan in plans[1:])

    _run(step)


def test_the_table_keeps_no_query(on_loop):
    prebuilt = [_filtered()]

    async def step():
        # A query of one request leaves no entry, also if its parent is prebuilt.
        for number in range(300):
            rows = prebuilt[0].filter(pk__gt=number).annotate(score=F("pk") + number)
            assert type(rows.query) is Query
            for terminal in ("all", "count", "exists"):
                assert compile_rows(rows, terminal) is not None
        # A plan keeps the expressions of its ORDER BY, thus they must not hold an entry.
        for rows in [_authors().order_by(F("name").desc(nulls_last=True)) for _ in range(4)]:
            for _ in range(4):
                assert compile_rows(rows) is not None
        del rows
        gc.collect()
        assert len(_orm_reuse._REUSE) == 0
        rows = prebuilt.pop()
        for terminal in ("all", "count", "exists"):
            _warm(rows, terminal)
        assert len(_orm_reuse._REUSE) == 3
        query, leaf = weakref.ref(rows.query), weakref.ref(rows.query.where.children[1])
        del rows
        gc.collect()
        assert query() is leaf() is None
        assert len(_orm_reuse._REUSE) == 0

    _run(step)


def test_the_table_has_a_limit(on_loop):
    limit = 1024
    many = [_authors().filter(pk=number) for number in range(limit + 200)]
    later = [_authors().filter(pk=number) for number in range(10)]

    def plans(prepared):
        return [_orm_native.filtered_plan(rows.all(), "all") for rows in prepared]

    def reused(prepared):
        return sum(old is new for old, new in zip(plans(prepared), plans(prepared), strict=True))

    async def step():
        for _ in range(8):
            plans(many)
        assert len(_orm_reuse._REUSE) == limit
        # The other queries must not replace those that the application still reads.
        assert reused(many) == limit
        assert [_native(rows.all())[1][0][1] for rows in many] == list(range(len(many)))
        assert reused(later) == 0
        for _ in range(limit):
            plans(later)
        # The first ones had no more reads.
        assert reused(later) == len(later)
        many.clear()
        later.clear()
        gc.collect()
        assert len(_orm_reuse._REUSE) == 0

    _run(step)


def test_a_query_with_many_variants_stays_in_one_entry(on_loop):
    """Each request can derive another query from the same objects."""
    rows = _filtered()

    async def step():
        for number in range(1, 40):
            for _ in range(2):
                view = rows.all()[number : number * 2]
                assert _native(view) == _django(rows.all()[number : number * 2])
        assert len(_orm_reuse._REUSE) == 1

    _run(step)


def test_threads_share_a_prebuilt_query(on_loop):
    """A thread can edit the query while others read it."""
    rows = _filtered()
    leaf = rows.query.where.children[1]
    connection = connections[pg.ALIAS]
    results, stop = [], threading.Event()

    async def step():
        _warm(rows)

        def read():
            while not stop.is_set():
                results.append(_orm_native.compile_select(rows.all(), connection, "all", private=True)[1])

        threads = [threading.Thread(target=read) for _ in range(4)]
        for thread in threads:
            thread.start()
        for number in range(400):
            leaf.rhs = [number, number + 1]
            assert _native(rows.all())[1][1:] == [(type(p), p) for p in django_sql(rows.all(), "all")[1][1:]]
        stop.set()
        for thread in threads:
            thread.join()
        assert results and all(second == first + 1 for _, first, second in results)
        assert _native(rows.all()) == _django(rows.all())

    _run(step)
