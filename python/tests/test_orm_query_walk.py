"""The resolved SQL walk must be safe with mutable expressions and opaque values."""

from __future__ import annotations

from functools import partial

import pytest
from django.db import models

from django_bolt import _orm_eligibility as eligibility
from django_bolt import _orm_native, _orm_resolved, _orm_schema
from django_bolt._orm_resolved_lookups import LOOKUP_GUARDS

from .test_orm_differential import POSTGRES, Item


@pytest.fixture(params=[False, True], ids=["query_and_rows", "sql_only"])
def eligible(request):
    return partial(eligibility.can_compile_query, sql_only=request.param)


@pytest.mark.parametrize("kind", ["container", "value", "column", "predicate", "where", "table"])
def test_query_walk_rechecks_live_instance_hooks(monkeypatch, eligible, kind):
    query = Item.objects.filter(rank__in=[1, 2], size=7).annotate(trace=models.Value(1)).query
    where = query.where
    predicate = where.children[0]
    assert eligible(query)
    if kind == "container":
        predicate.rhs.append(object())
    else:
        target = {
            "value": query.annotations["trace"],
            "column": predicate.lhs,
            "predicate": predicate,
            "where": where,
            "table": next(iter(query.alias_map.values())),
        }[kind]
        monkeypatch.setitem(vars(target), "as_postgresql", object())
    assert not eligible(query)


@pytest.mark.parametrize("part", ["join_field", "join_fields", "filtered_relation", "as_postgresql", "rhs"])
def test_query_walk_rechecks_join_and_related_lookup_operands(monkeypatch, eligible, part):
    query = Item.objects.filter(owner_id__in=[1, 2]).filter(owner__size=1).query
    join = next(node for node in query.alias_map.values() if type(node) is eligibility.Join)
    lookup = query.where.children[0]
    assert eligible(query)
    with monkeypatch.context() as patch:
        if part == "rhs":
            patch.setitem(vars(lookup), part, [1, object()])
        else:
            patch.setitem(vars(join), part, object())
        assert not eligible(query)
    assert eligible(query)


@pytest.mark.parametrize("name", ["identity", "_constructor_args"])
def test_sql_walk_checks_all_join_attributes(monkeypatch, name):
    query = Item.objects.filter(owner__size=1).query
    join = next(node for node in query.alias_map.values() if type(node) is eligibility.Join)
    assert eligibility.can_compile_query(query, sql_only=True)
    monkeypatch.setitem(vars(join), name, object())
    assert not eligibility.can_compile_query(query, sql_only=True)


@pytest.mark.parametrize("name", ["as_postgresql", "get_source_expressions", "process_rhs", "lhs"])
def test_expression_guard_detects_changes_before_attribute_access(monkeypatch, eligible, name):
    class Trap:
        def __get__(self, instance, owner):
            raise AssertionError("bound a replaced expression descriptor")

    query = Item.objects.filter(size=1).query
    lookup = type(query.where.children[0])
    assert eligible(query)
    with monkeypatch.context() as patch:
        patch.setattr(lookup, name, Trap(), raising=False)
        if name == "process_rhs":
            # This is checked by the lookup renderer independently.

            assert not LOOKUP_GUARDS[lookup].unchanged()
        else:
            assert not eligible(query)
    assert eligible(query)


def test_unknown_values_never_call_a_metaclass_or_container_protocol(eligible):
    class Meta(type):
        def __hash__(cls):
            raise AssertionError("hashed an unknown class")

    class Trap(list, metaclass=Meta):
        def __iter__(self):
            raise AssertionError("iterated user data")

        def __len__(self):
            raise AssertionError("called user __len__")

    query = Item.objects.filter(pk__in=[1]).query
    data = []
    data.append(data)
    query.where.children[0].rhs = [data, {"metadata": [None, (Trap(),)]}]
    assert not eligible(query)


def test_repeated_and_cyclic_containers_do_not_hide_deferred_values(eligible):
    query = Item.objects.filter(pk__in=[1]).query
    shared = [1, 2, {3, 4}]
    cycle = {"shared": shared}
    cycle["self"] = cycle
    query.where.children[0].rhs = [cycle, shared] * 10
    assert eligible(query)
    shared.append(models.Value(object()))
    assert not eligible(query)


@pytest.mark.parametrize("index", [0, 1])
def test_combined_reads_recheck_each_live_operand(eligible, index):
    left = Item.objects.filter(rank__in=[1, 2]).order_by().values("pk")
    right = Item.objects.filter(rank__in=[3, 4]).order_by().values("pk")
    query = left.union(right).order_by("pk").query
    assert eligible(query)
    rhs = query.combined_queries[index].where.children[0].rhs
    rhs.append(object())
    assert not eligible(query)
    rhs.pop()
    assert eligible(query)


class LowercaseField(models.CharField):
    def from_db_value(self, value, expression, connection):
        raise AssertionError("ran the result converter during compilation")

    def get_db_prep_value(self, value, connection, prepared=False):
        raise AssertionError("prepared a parameter during validation")


class Record(models.Model):
    text = LowercaseField(max_length=30)

    class Meta:
        app_label = "orm_query_walk"


def test_projected_metadata_does_not_allow_a_bound_value(monkeypatch):
    eligible = partial(eligibility.can_compile_query, sql_only=True)
    rows = Record.objects.values("text")
    assert eligible(rows.query)
    assert not eligibility.can_compile_query(rows.query)
    # Django can share the exact cached Col across SELECT and WHERE.
    filtered = rows.filter(text="hello")
    assert filtered.query.select[0] is filtered.query.where.children[0].lhs
    assert not eligible(filtered.query)
    assert not eligible(Record.objects.filter(pk__in=rows).query)
    assert eligible(rows.query)
    col = rows.query.select[0]
    with monkeypatch.context() as patch:
        patch.setattr(col, "as_postgresql", lambda *_: ("broken", ()), raising=False)
        assert not eligible(rows.query)
    with monkeypatch.context() as patch:
        patch.setattr(LowercaseField, "select_format", lambda *_: ("broken", ()))
        assert not eligible(rows.query)


@pytest.mark.parametrize(
    ("owner", "name"),
    [
        (models.expressions.Col, "__new__"),
        (models.expressions.Expression, "__new__"),
        (models.OrderBy, "__new__"),
        (eligibility.PositionRef, "__new__"),
        (models.expressions.Ref, "__new__"),
        (eligibility.PositionRef, "refs"),
        (models.expressions.Col, "alias"),
        (models.expressions.Col, "target"),
        (models.expressions.Col, "output_field"),
        (models.expressions.Col, "identity"),
        (models.expressions.Col, "_constructor_args"),
        (models.Field, "column"),
        (models.IntegerField, "column"),
        (models.AutoField, "column"),
        (eligibility.BaseTable, "table_name"),
        (eligibility.BaseTable, "table_alias"),
        (eligibility.WhereNode, "_contains_aggregate"),
        (eligibility.WhereNode, "contains_over_clause"),
        (models.lookups.IntegerFieldExact, "contains_aggregate"),
        (models.lookups.IntegerFieldExact, "contains_over_clause"),
    ],
)
def test_live_layout_descriptors_are_not_bound_on_either_path(monkeypatch, owner, name):
    def unexpected(*args):
        raise AssertionError("bound an application descriptor")

    query = Item.objects.filter(size=1).query
    schema = _orm_schema.schema_for(Item)
    lookups = schema.plan.filter(models.Q, (), {"size": 1}, False).lookups()
    assert schema.accepts(lookups)
    assert eligibility.can_compile_query(query, sql_only=True)
    with monkeypatch.context() as patch:
        patch.setattr(owner, name, property(unexpected), raising=False)
        assert not schema.accepts(lookups)
        assert not eligibility.can_compile_query(query, sql_only=True)
    assert schema.accepts(lookups)
    assert eligibility.can_compile_query(query, sql_only=True)


@pytest.mark.parametrize("explicit", [False, True])
def test_field_name_ordering_respects_late_order_by_hook(monkeypatch, explicit):
    monkeypatch.setattr(_orm_native, "enabled", True)
    query = (Item.objects.order_by("size") if explicit else Item.objects.all()).query
    compiler = query.get_compiler(connection=POSTGRES)
    assert _orm_resolved.compile_statement(compiler) is not None

    def order(self, compiler, connection):
        return "1 DESC", ()

    monkeypatch.setattr(models.OrderBy, "as_postgresql", order, raising=False)
    compiler = query.get_compiler(connection=POSTGRES)
    assert _orm_resolved.compile_statement(compiler) is None
    assert _orm_resolved.render(compiler)[0].endswith("ORDER BY 1 DESC")
