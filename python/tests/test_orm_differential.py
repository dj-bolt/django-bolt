"""Compare generated reads with Django's PostgreSQL compiler without opening a connection."""

from __future__ import annotations

import operator

import django
import pytest
from django.core.exceptions import EmptyResultSet
from django.db import models
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models import Q
from django.db.models.query import MAX_GET_RESULTS
from hypothesis import example, given, settings
from hypothesis import strategies as st
from psycopg.types.numeric import Int2, Int4, Int8

from django_bolt import _core


class Item(models.Model):
    uid = models.AutoField(primary_key=True, db_column="item key")
    label = models.TextField(null=True)
    live = models.BooleanField(null=True)
    rank = models.SmallIntegerField()
    size = models.IntegerField(null=True)
    total = models.BigIntegerField()
    weight = models.FloatField()
    owner = models.ForeignKey("self", on_delete=models.CASCADE, null=True, related_name="+")

    class Meta:
        app_label = "orm_differential"
        ordering = ("-size",)


POSTGRES = DatabaseWrapper({"OPTIONS": {}})
ADAPTERS = (Int2, Int4, Int8)
KINDS = ("auto", "text", "bool", "int2", "int4", "int8", "float", "auto")
COLUMNS = tuple(
    (field.name, field.attname, field.column, kind, field.null)
    for field, kind in zip(Item._meta.concrete_fields, KINDS, strict=True)
)
NAMES = ("pk", *(field.attname for field in Item._meta.concrete_fields))
NUMBER = st.integers(-10, 10)
TEXT = st.text(alphabet="abé猫%_\\'", max_size=8)


@st.composite
def text_lookup(draw):
    lookup = draw(st.sampled_from(("exact", "iexact", "startswith", "icontains", "endswith")))
    return Q(**{f"label__{lookup}": draw(TEXT)})


PREDICATES = st.recursive(
    st.one_of(
        st.builds(Q, pk__in=st.lists(st.none() | NUMBER, max_size=5)),
        st.builds(Q, size__in=st.lists(st.none() | NUMBER, max_size=5)),
        st.builds(Q, live=st.none() | st.booleans()),
        st.builds(Q, size__range=st.tuples(NUMBER, NUMBER)),
        st.builds(Q, label__isnull=st.booleans()),
        st.builds(Q, weight__in=st.lists(st.sampled_from((0.0, -0.0, 1.25)), max_size=4)),
        text_lookup(),
    ),
    lambda q: st.one_of(st.builds(operator.invert, q), st.builds(operator.and_, q, q), st.builds(operator.or_, q, q)),
    max_leaves=6,
)


def new_plan():
    return _core._orm_query(Item._meta.db_table, COLUMNS, 0, Item._meta.ordering, django.VERSION[:2])


def assert_compiles(plan, terminal, query):
    assert plan is not None
    try:
        sql, params = query.get_compiler(connection=POSTGRES).as_sql()
    except EmptyResultSet:
        sql, params = "", ()
    actual = plan.compile(terminal, ADAPTERS)
    assert actual == (sql, params)
    # Python equality hides different psycopg integer widths and opposite signs of zero.
    assert [(type(v), repr(v)) for v in actual[1]] == [(type(v), repr(v)) for v in params]


@settings(derandomize=True)
@given(
    filters=st.lists(st.tuples(st.booleans(), PREDICATES), min_size=1, max_size=3),
    order=st.none() | st.lists(st.sampled_from((*NAMES, *(f"-{name}" for name in NAMES))), max_size=4),
    fields=st.none() | st.lists(st.sampled_from(NAMES), unique=True, max_size=5),
    slices=st.lists(st.tuples(st.integers(0, 5), st.none() | st.integers(0, 30)), max_size=2),
)
@example(
    filters=[
        (True, Q(label__icontains="é%_\\") | ~Q(live=False)),
        (False, Q(size__range=(-1, 2)) & Q(weight__in=[-0.0, 0.0])),
    ],
    order=["-pk", "uid", "pk"],
    fields=["uid", "pk", "size"],
    slices=[(1, 8), (2, None)],
)
@example(filters=[(False, Q(live=True))], order=[], fields=["pk"], slices=[])
@example(filters=[(False, Q(pk__in=[]))], order=[], fields=None, slices=[(0, 2)])
@example(filters=[(False, Q(live=False))], order=[], fields=[], slices=[(2, 1)])
def test_select_matches_django(filters, order, fields, slices):
    plan = new_plan()
    qs = Item.objects.all()
    for exclude, expr in filters:
        kwargs = {"total__gt": -(2**40), "rank__lte": 12}
        plan = plan.filter(Q, (expr,), kwargs, exclude)
        qs = (qs.exclude if exclude else qs.filter)(expr, **kwargs)
    if order is not None:
        plan = plan.order_by(tuple(order))
        qs = qs.order_by(*order)
    if fields is not None:
        plan = plan.project(tuple(fields))
        qs = qs.values(*fields)
    # Compile COUNT(*) before slicing. QuerySet.count() would execute the aggregate.
    count = qs.order_by().query
    count.clear_select_clause()
    count.add_annotation(models.Count("*"), "__count")
    assert_compiles(plan, "count", count)
    for start, stop in slices:
        plan = plan.slice(start, stop)
        qs = qs[start:stop]

    assert_compiles(plan, "all", qs.query)
    assert_compiles(plan, "exists", qs.query.exists())
    for_get = qs if qs.query.is_sliced else qs.order_by()
    assert_compiles(plan, "get", for_get[:MAX_GET_RESULTS].query)
    # Django 6.1 respects an explicit order_by(). Empty slices are always ordered.
    ordered = qs.ordered or (django.VERSION >= (6, 1) and not qs.query.default_ordering)
    if not ordered and qs.query.is_sliced:
        with pytest.raises(TypeError, match="slice"):
            qs.first()
        assert plan.compile("first", ADAPTERS) is None
    else:
        first = qs if ordered else qs.order_by("pk")
        assert_compiles(plan, "first", first[:1].query)
    if qs.query.is_sliced:
        with pytest.raises(TypeError, match="slice"):
            qs.last()
        assert plan.compile("last", ADAPTERS) is None
    else:
        last = qs.reverse() if ordered else qs.order_by("-pk")
        assert_compiles(plan, "last", last[:1].query)


@pytest.mark.parametrize(
    "expr",
    [
        Q(size__in=[None]),
        Q(size__in=[None, 3, 3]),
        Q(size__in=[None, 3]) | Q(live=False),
        Q(label__in=["x", None]) & Q(live__in=[None, False]),
        Q(owner_id__in=[None, 3]) | Q(pk__in=[]),
    ],
)
def test_nullable_in_with_none_matches_django(expr):
    # Django 6.1 changed which NULL rows match the negated lookup.
    plan = new_plan()
    assert_compiles(plan.filter(Q, (expr,), {}, True), "all", Item.objects.exclude(expr).query)
    assert_compiles(plan.filter(Q, (~expr,), {}, False), "all", Item.objects.filter(~expr).query)
    assert_compiles(plan.filter(Q, (expr,), {}, False), "all", Item.objects.filter(expr).query)
    assert_compiles(plan.filter(Q, (~expr,), {}, True), "all", Item.objects.exclude(~expr).query)
