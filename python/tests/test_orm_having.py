"""Compare aggregate and scalar Q predicates with unmodified Django queries."""

from __future__ import annotations

import pytest
from django.db.models import Count, F, Q, Sum
from django.db.models.lookups import GreaterThan
from django.test.utils import register_lookup

from django_bolt import _orm_expressions
from django_bolt._orm_native import _filter_plan

from .test_orm_differential import POSTGRES, Item, assert_compiles
from .test_orm_expressions import compare, pending, plan_for


def annotated(group):
    state = pending()
    qs = Item.objects.all()
    if group:
        qs = qs.values("live")
        state = state._replace(plan=state.plan.project(("live",)))
    aliases = {"adjusted": F("size") + 8}
    state = state._replace(plan=plan_for(state, (), aliases, False))
    qs = qs.alias(**aliases)
    aggregates = {"num": Count("uid", filter=Q(label__startswith="λ%")), "tally": Sum("size")}
    state = state._replace(plan=plan_for(state, (), aggregates, True))
    return state, qs.annotate(**aggregates)


@pytest.mark.parametrize("group", [False, True])
@pytest.mark.parametrize("exclude", [False, True])
@pytest.mark.parametrize(
    "condition",
    [
        Q(num__gt=1) | Q(size__isnull=True),
        Q(num__gte=2) & Q(label__contains="x"),
        ~(Q(size=2) | Q(num__gt=3)),
        ~(Q(num__lt=2) & Q(size=1)),
        (Q(num__lte=9) | Q(size__range=(1, 3))) & ~Q(label="a"),
        (Q(num__gt=5) | Q(adjusted__lte=3)) & (Q(live=False) | Q(tally__isnull=True)),
        Q(num__in=[1, 2, 1, None]) | Q(tally__range=(3, 6)),
        Q(num__in=[]) | Q(size=7),
        Q(adjusted__lt=2) | Q(label__isnull=False),
        Q(num__gt=1) | Q(owner__size__isnull=True),
    ],
)
def test_mixed_predicate_partition_matches_django(group, exclude, condition):
    state, qs = annotated(group)
    state, plan = _filter_plan(state, (condition,), {}, exclude)
    qs = qs.exclude(condition) if exclude else qs.filter(condition)
    compare(state._replace(plan=plan), qs)


def test_multiple_steps_preserve_parameter_order_and_original_inputs():
    state, qs = annotated(True)
    values = [1, 2, 1]
    condition = Q(num__in=values) | Q(size=4)
    for args, kwargs in [
        ((), {"num__gte": 1}),
        ((condition,), {"live": True}),
        ((), {"adjusted__lt": 13}),
        ((), {"num__lte": 5, "size__lte": 7}),
        ((Q(adjusted__gt=2) & Q(tally__isnull=False),), {}),
        ((), {"num__range": (1, 9)}),
    ]:
        state, plan = _filter_plan(state, args, kwargs, False)
        assert plan is not None
        state = state._replace(plan=plan)
        qs = qs.filter(*args, **kwargs)
    values.clear()
    condition.children.clear()
    compare(state, qs)


def test_empty_having_stops_execution():
    state, qs = annotated(True)
    kwargs = {"num__in": []}
    plan = state.plan.filter(Q, (), kwargs, False)
    qs = qs.filter(**kwargs)
    assert_compiles(plan, "all", qs.query)
    assert_compiles(plan, "exists", qs.query.exists())


def test_replay_uses_lookup_selected_when_filter_was_built():
    class Replaced(GreaterThan):
        def as_sql(self, *args, **kwargs):
            raise AssertionError("unexpected replacement lookup")

    state, qs = annotated(True)
    condition = Q(num__gt=1) | Q(label=None)
    plan = state.plan.filter(Q, (condition,), {}, False)
    expected = qs.filter(condition).query.get_compiler(connection=POSTGRES).as_sql()
    assert _orm_expressions.unchanged(plan)
    with register_lookup(qs.query.annotations["num"].output_field, Replaced):
        assert not _orm_expressions.unchanged(plan)
        replay = state._replace(plan=plan).resolve()
        assert replay.get_compiler(connection=POSTGRES).as_sql() == expected


@pytest.mark.parametrize("group", [False, True])
@pytest.mark.parametrize(
    ("key", "expression"),
    [
        ("num__gte", F("size")),
        ("num__gt", F("owner__size")),
        ("num__lt", F("rank") + 3),
        ("num__gt", F("adjusted")),
        ("num__gt", F("tally")),
        ("size__lt", F("num")),
        ("adjusted__gte", F("num")),
    ],
)
def test_having_field_comparisons_group_both_operands(group, key, expression):
    state, qs = annotated(group)
    for args, kwargs in [
        ((Q(num__gt=2) | Q(label="abc"),), {}),
        ((), {key: expression}),
        ((Q(tally__isnull=True) | Q(live=True),), {}),
    ]:
        state, plan = _filter_plan(state, args, kwargs, False)
        assert plan is not None
        state = state._replace(plan=plan)
        qs = qs.filter(*args, **kwargs)
    compare(state, qs)


@pytest.mark.parametrize("exclude", [False, True])
@pytest.mark.parametrize(
    "condition",
    [
        Q(num__gt=F("size")) | Q(label="a"),
        Q(size__lte=F("num")) & Q(rank=7),
        Q(adjusted__gte=F("num")) | Q(tally__gt=F("rank") + 5),
        ~Q(num__gt=F("tally")) | Q(size__lt=F("rank")),
        Q(tally__lte=F("adjusted")) & Q(num__gt=F("rank") + 3),
        Q(size__gt=F("owner__size")) | Q(num__gt=F("size")),
        Q(num__gt=F("owner__rank")) | Q(live=True),
        Q(rank__gt=F("total") + 8) | (Q(tally__isnull=False) & Q(size=F("rank"))),
    ],
)
def test_nested_comparisons_have_the_same_join_and_group_semantics_as_django(condition, exclude):
    state, qs = annotated(True)
    state, plan = _filter_plan(state, (condition,), {}, exclude)
    qs = qs.exclude(condition) if exclude else qs.filter(condition)
    compare(state._replace(plan=plan), qs)


@pytest.mark.parametrize("exclude", [False, True])
@pytest.mark.parametrize(
    "condition",
    [
        Q(size__gt=F("rank")) | Q(live=True),
        Q(rank=F("size")) & Q(size__lt=F("total")),
        Q(size__gte=F("size")) | Q(label="a"),
        Q(size__lte=F("rank") + 3) & ~Q(rank__gt=F("size")),
        Q(size=F("owner__rank")) | Q(owner__size__gt=F("rank")),
    ],
)
def test_nested_column_comparisons_without_annotations(condition, exclude):
    state, plan = _filter_plan(pending(), (condition,), {}, exclude)
    qs = Item.objects.exclude(condition) if exclude else Item.objects.filter(condition)
    compare(state._replace(plan=plan), qs)


def test_nested_expression_snapshot_survives_input_mutation():
    state, qs = annotated(True)
    field = F("size")
    condition = Q(num__gte=field + 3) | Q(live=None)
    state, plan = _filter_plan(state, (condition,), {}, False)
    field.name = "rank"
    condition.children.clear()
    compare(state._replace(plan=plan), qs.filter(Q(num__gte=F("size") + 3) | Q(live=None)))


@pytest.mark.parametrize(
    "rhs",
    [
        F("num") + 1,
        2 + F("num") + F("num"),
        F("num") * (F("rank") + 2),
        F("tally") + F("adjusted"),
        F("num") - F("owner__rank"),
    ],
)
@pytest.mark.parametrize("nested", [False, True])
def test_arithmetic_on_filtered_aggregates_keeps_group_keys_and_bind_order(rhs, nested):
    state, qs = annotated(True)
    if nested:
        args, kwargs = (Q(size__gte=rhs) | Q(live=True),), {}
    else:
        args, kwargs = (), {"size__gte": rhs}
    state, plan = _filter_plan(state, args, kwargs, False)
    assert plan is not None
    compare(state._replace(plan=plan), qs.filter(*args, **kwargs))


@pytest.mark.parametrize("first", [Q(rank__lt=F("owner__rank")), Q(owner__size__gt=1), Q(owner__rank=3) | Q(live=True)])
@pytest.mark.parametrize("second", [Q(owner__rank__gt=F("num") + 3), Q(owner__rank__in=[1, 3]), Q(owner__size=2)])
def test_negation_reuses_inner_or_outer_join_from_earlier_filter(first, second):
    state, qs = annotated(True)
    for condition, exclude in [(first, False), (second, True)]:
        state, plan = _filter_plan(state, (condition,), {}, exclude)
        assert plan is not None
        state = state._replace(plan=plan)
        qs = qs.exclude(condition) if exclude else qs.filter(condition)
    compare(state, qs)
