"""Check expression snapshots and type inference against Django's compiler."""

from __future__ import annotations

import pytest
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models import Avg, Count, F, FloatField, Q, Sum, Value
from django.db.models.expressions import CombinedExpression
from django.db.models.signals import post_init
from django.db.models.sql.query import Query
from hypothesis import given, settings
from hypothesis import strategies as st

from django_bolt import _orm_expressions as expr
from django_bolt import _orm_relations, _orm_rows, _orm_schema
from django_bolt._orm_native import _annotation_plan, _filter_plan, _Pending

from .test_orm_differential import POSTGRES, Item, assert_compiles
from .test_orm_rows import Link, Reading


def test_snapshot_keeps_data_separate_from_operators():
    score = F("score")
    bonus = Value(3)
    result = (score + bonus) * 2
    plan = expr.scalar(result)
    assert plan == ("*", ("+", ("F", "score"), ("V", 3)), ("V", 2))
    score.name = "other"
    bonus.value = 9
    assert plan == ("*", ("+", ("F", "score"), ("V", 3)), ("V", 2))
    assert expr.scalar(result) is None
    assert expr.scalar(CombinedExpression(F("score"), "foo --", Value(3))) is None


def test_expression_hooks_are_checked_before_inspection(monkeypatch):
    wrapper = DatabaseWrapper({"OPTIONS": {}})
    assert expr.standard(wrapper)

    def unexpected(*args, **kwargs):
        raise AssertionError("called a user hook")

    x = F("id") + 1
    with monkeypatch.context() as patch:
        patch.setattr(CombinedExpression, "as_postgresql", unexpected, raising=False)
        assert not expr.standard(wrapper)
        assert expr.scalar(x) is None
    assert expr.standard(wrapper)
    with monkeypatch.context() as patch:
        patch.setattr(wrapper.ops, "combine_expression", unexpected)
        assert not expr.standard(wrapper)
    assert expr.standard(wrapper)


def test_expression_guards_never_coerce_inputs():
    class Custom:
        def __repr__(self):
            raise AssertionError

        def __eq__(self, other):
            raise AssertionError

        def __hash__(self):
            raise AssertionError

    class CustomF(F):
        def __getattribute__(self, name):
            raise AssertionError

    assert expr.scalar(Custom()) is None
    assert expr.scalar(object.__new__(CustomF)) is None
    assert expr.scalar(F("x") + Value(Custom())) is None
    recursive = F("x") + 2
    recursive.rhs = recursive
    assert expr.scalar(recursive) is None


def plan_for(state, args, kwargs, select):
    return _annotation_plan(state, args, kwargs, select)[1]


def pending():
    schema = _orm_schema.schema_for(Item)
    assert schema is not None
    return _Pending(Item, schema, schema.plan)


def compare(state, qs, *, exists=True):
    assert state.plan is not None
    assert_compiles(state.plan, "all", qs.query)
    if exists:
        assert_compiles(state.plan, "exists", qs.query.exists())
    assert (
        state.resolve().get_compiler(connection=POSTGRES).as_sql()
        == qs.query.get_compiler(connection=POSTGRES).as_sql()
    )


@pytest.mark.parametrize(
    ("expression", "value"),
    [
        (F("uid"), 4),
        (F("weight"), 3.5),
        (F("weight") - 1, 4),
        (F("rank") + 4, 6),
        (F("label"), "αλ%"),
        (F("total"), 2**42),
        (Avg("size"), 1),
        (Sum("rank"), 2),
        (Count("pk"), 1),
    ],
)
def test_filtering_aliases_uses_the_expressions_output_field(expression, value):
    state = pending()
    state = state._replace(plan=plan_for(state, (), {"other": expression}, True))
    assert state.plan is not None
    state = state._replace(plan=state.plan.filter(Q, (), {"other": value}, False))
    compare(state, Item.objects.annotate(other=expression).filter(other=value))


def test_grouped_having_without_a_column():
    state = pending()
    state = state._replace(plan=plan_for(state, (), {"static": Value("plain")}, True).project(("static",)))
    state = state._replace(plan=plan_for(state, (), {"total_size": Sum("size")}, True))
    assert state.plan is not None
    state = state._replace(
        plan=state.plan.filter(Q, (), {"total_size__gte": 0}, False).project(("total_size",)).order_by(())
    )
    compare(
        state,
        Item.objects.values(static=Value("plain"))
        .annotate(total_size=Sum("size"))
        .filter(total_size__gte=0)
        .values_list("total_size", flat=True)
        .order_by(),
    )


@settings(derandomize=True, max_examples=150)
@given(
    fields=st.none() | st.lists(st.sampled_from(("size", "rank", "pk", "label", "live", "owner_id")), unique=True),
    order=st.none() | st.lists(st.sampled_from(("size", "pk", "-pk", "-num", "live", "adjusted")), max_size=3),
    mask=st.none() | st.lists(st.sampled_from(("label", "adjusted", "size", "num", "pk")), unique=True),
    n=st.integers(-10, 10),
    having=st.booleans(),
)
def test_grouping_order_and_projection_match_django(fields, order, mask, n, having):
    state = pending()
    qs = Item.objects.all()
    if fields is not None:
        state = state._replace(plan=state.plan.project(tuple(fields)))
        qs = qs.values(*fields)
    inputs = {
        "adjusted": n + F("rank"),
        "num": Count("uid", filter=Q(label__contains="λ%")),
    }
    state = state._replace(plan=plan_for(state, (), inputs, True))
    qs = qs.annotate(**inputs)
    if order is not None:
        state = state._replace(plan=state.plan.order_by(tuple(order)))
        qs = qs.order_by(*order)
    if mask is not None:
        state = state._replace(plan=state.plan.project(tuple(mask)))
        qs = qs.values(*mask)
    if having:
        state = state._replace(plan=state.plan.filter(Q, (), {"num__gt": n}, False))
        qs = qs.filter(num__gt=n)
    compare(state, qs)


def test_annotated_rows_recheck_constructor_and_signal_hooks():
    schema = _orm_schema.schema_for(Reading)
    state = _Pending(Reading, schema, schema.plan)
    state = state._replace(plan=plan_for(state, (), {"next_id": F("pk") + 1}, True))
    qs = Reading.objects.all()
    shape = expr.row_shape(qs, schema, state.plan)
    rows = [(7, "xyz", True, 8)]
    expected = _orm_rows.native_rows(qs, shape, rows, "replica")[0]
    assert expected.next_id == 8 and expected._state.db == "replica"
    seen = []

    def initialized(sender, instance, **kwargs):
        seen.append((instance.pk, hasattr(instance, "next_id")))

    post_init.connect(initialized, sender=Reading)
    try:
        assert _orm_rows.native_rows(qs, shape, rows, "replica", defer_hooks=True) is None
        assert not seen
        actual = _orm_rows.native_rows(qs, shape, rows, "replica")[0]
        assert seen == [(7, False)]
        assert actual.next_id == expected.next_id
    finally:
        post_init.disconnect(initialized, sender=Reading)


@pytest.mark.parametrize("sender", [Link, Reading])
def test_annotated_joins_keep_live_constructor_hooks(sender):
    schema = _orm_relations.select_related(_orm_schema.schema_for(Link), ("source",))
    state = _Pending(Link, schema, schema.plan.select_related(("source",)))
    plan = plan_for(state, (), {"next_id": F("pk") + 1}, True)
    qs = Link.objects.select_related("source").annotate(next_id=F("pk") + 1)
    shape = expr.row_shape(qs, schema, plan)
    assert shape is not None
    rows = [(3, 7, None, 4, 7, "test", True)]
    seen = []

    def initialized(sender, instance, **kwargs):
        seen.append((instance.pk, hasattr(instance, "next_id")))

    post_init.connect(initialized, sender=sender)
    try:
        assert expr.row_shape(qs, schema, plan) is None
        assert _orm_rows.native_rows(qs, shape, rows, "replica", defer_hooks=True) is None
        assert not seen
        (joined,) = _orm_rows.native_rows(qs, shape, rows, "replica")
        assert seen == [(3 if sender is Link else 7, False)]
        assert joined.next_id == 4 and joined.source.label == "test"
    finally:
        post_init.disconnect(initialized, sender=sender)
    assert expr.row_shape(qs, schema, plan) is not None


def test_unsupported_aggregate_shapes_and_hooks_defer_without_resolution(monkeypatch):
    state = pending()
    for value in (
        Sum("size", default=F("size")),
        Sum(F("size"), output_field=FloatField()),
        Count("missing"),
        Count("size", filter=Q(missing=1)),
        Value(None),
        F("uid") + Value("not numeric"),
    ):
        assert plan_for(state, (), {"result": value}, True) is None

    class CustomCount(Count):
        def __getattribute__(self, name):
            raise AssertionError

    assert plan_for(state, (), {"result": object.__new__(CustomCount)}, True) is None
    assert plan_for(state, (), {'x" AS injected': F("uid")}, True) is None
    assert plan_for(state, (), {"result": Count("uid")}, True) is not None

    def unexpected(*args, **kwargs):
        raise AssertionError

    monkeypatch.setattr(Query, "add_annotation", unexpected)
    assert plan_for(state, (), {"result": Count("uid")}, True) is None


@settings(derandomize=True, max_examples=120)
@given(
    lhs=st.sampled_from(("size", "pk", "rank", "total", "owner__size")),
    rhs=st.sampled_from(("size", "pk", "rank", "total", "owner__size")),
    op=st.sampled_from(("exact", "gt", "gte", "lt", "lte")),
    delta=st.none() | st.integers(-12, 12),
    before=st.booleans(),
    after=st.booleans(),
)
def test_column_comparisons_match_django(lhs, rhs, op, delta, before, after):
    state = pending()
    qs = Item.objects.all()
    if before:
        condition = Q(live=True) | Q(size__gt=3)
        qs = qs.filter(condition)
        state = state._replace(plan=state.plan.filter(Q, (condition,), {}, False))
    expression = F(rhs)
    if delta is not None:
        expression = expression + delta
    kwargs = {f"{lhs}__{op}": expression, "label__startswith": "a_"}
    state, plan = _filter_plan(state, (), kwargs, False)
    assert plan is not None
    state = state._replace(plan=plan)
    qs = qs.filter(**kwargs)
    if after:
        qs = qs.filter(total__lt=20, live=True)
        state = state._replace(plan=state.plan.filter(Q, (), {"total__lt": 20, "live": True}, False))
    compare(state, qs)
