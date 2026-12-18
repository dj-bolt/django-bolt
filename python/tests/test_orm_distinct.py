"""Check DISTINCT SQL, parameters and lazy query replay against stock Django."""

from __future__ import annotations

import pytest
from django.db.models import Count, F, Q
from django.db.models.query import MAX_GET_RESULTS

from .test_orm_differential import ADAPTERS, Item, assert_compiles, new_plan
from .test_orm_expressions import compare, pending, plan_for


@pytest.mark.parametrize("projection", [None, (), ("label",), ("live", "size"), ("pk", "owner_id")])
@pytest.mark.parametrize("keys", [(), ("live",), ("live", "size")])
@pytest.mark.parametrize("sliced", [False, True])
def test_distinct_terminals(projection, keys, sliced):
    state = pending()
    order = ("live", "-size", "uid", "size")
    plan = state.plan.filter(Q, (), {"rank__gte": 3}, False).order_by(order).distinct(keys)
    qs = Item.objects.filter(rank__gte=3).order_by(*order).distinct(*keys)
    if projection is not None:
        plan = plan.project(projection)
        qs = qs.values(*projection)
    if sliced:
        plan = plan.slice(1, 8)
        qs = qs[1:8]
    else:
        assert_compiles(plan, "last", qs.reverse()[:1].query)
    compare(state._replace(plan=plan), qs)
    assert_compiles(plan, "first", qs[:1].query)
    ordered = qs if keys or sliced else qs.order_by()
    assert_compiles(plan, "get", ordered[:MAX_GET_RESULTS].query)


@pytest.mark.parametrize("name", ["adjusted", "a"])
def test_sliced_exists_retains_distinct_expressions_and_parameter_order(name):
    state = pending()
    fields = {"rank__gte": 3}
    expr = {name: F("uid") + 8}
    plan = plan_for(state, (), expr, True).filter(Q, (), fields, False).project((name,)).distinct(()).slice(1, 4)
    qs = Item.objects.annotate(**expr).filter(**fields).values(name).distinct()[1:4]
    compare(state._replace(plan=plan), qs)


def test_distinct_after_hidden_order_expression_binds_both_occurrences():
    state = pending()
    expr = {"adjusted": F("size") + 8}
    plan = plan_for(state, (), expr, False).order_by(("adjusted",)).project(("live",)).distinct(())
    qs = Item.objects.alias(**expr).order_by("adjusted").values("live").distinct()
    compare(state._replace(plan=plan), qs)


def test_distinct_keeps_parent_and_preserves_unsupported_operations_for_django():
    class Custom(str):
        def __str__(self):
            raise AssertionError("coerced a custom field")

    root = new_plan()
    on = root.distinct(("live",))
    all_rows = on.distinct(())
    assert root.distinct_fields is None and on.distinct_fields == ("live",) and all_rows.distinct_fields == ()
    assert root.slice(0, 1).distinct(()) is None
    for key in (Custom("live"), "live__invalid", 'live" OR', object()):
        assert root.distinct((key,)) is None
    assert on.compile_delete(ADAPTERS) is None
    assert on.compile_summary((("n", "COUNT", "*", False),), ADAPTERS) is None
    annotations = plan_for(pending(), (), {"n": Count("pk")}, True)
    assert annotations.distinct(("uid",)).compile("all", ADAPTERS) is None


@pytest.mark.parametrize("first", ["pk", "copy"])
def test_distinct_on_duplicate_positions_follow_django_version(first):
    state = pending()
    annotation = {"copy": F("uid")}
    fields = (first, "uid")
    plan = plan_for(state, (), annotation, True).project(fields).order_by(("uid",)).distinct(("uid",))
    qs = Item.objects.annotate(**annotation).values(*fields).order_by("uid").distinct("uid")
    compare(state._replace(plan=plan), qs)


def test_distinct_on_annotation_uses_its_own_position_and_falls_back_if_hidden():
    state = pending()
    annotation = {"copy": F("uid")}
    fields = ("uid", "copy")
    plan = plan_for(state, (), annotation, True).project(fields).order_by(("copy",)).distinct(("copy",))
    qs = Item.objects.annotate(**annotation).values(*fields).order_by("copy").distinct("copy")
    compare(state._replace(plan=plan), qs, exists=False)
    assert plan.compile("exists", ADAPTERS) is None
    assert plan.project(("uid",)).compile("all", ADAPTERS) is None
    compare(state._replace(plan=plan.slice(1, 3)), qs[1:3])


def test_distinct_with_meta_ordering_preserves_hidden_group_keys():
    state = pending()
    state = state._replace(plan=state.plan.project(("live",)))
    plan = plan_for(state, (), {"n": Count("uid")}, True).distinct(())
    qs = Item.objects.values("live").annotate(n=Count("uid")).distinct()
    compare(state._replace(plan=plan), qs)
    compare(state._replace(plan=plan.slice(1, 3)), qs[1:3])
