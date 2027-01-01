"""Read-only uses of converter fields retain the worker's real column objects."""

from __future__ import annotations

from copy import copy

import django
import pytest
from django.db import models
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models.query import get_related_populators

from django_bolt import _orm_native, _orm_resolved


def forbidden(*args, **kwargs):
    raise AssertionError("Application code ran during SQL compilation.")


class Description(models.TextField):
    get_db_prep_value = forbidden

    def from_db_value(self, value, expression, connection):
        self.calls.append((expression, connection))
        return f"loaded {value}"


class Item(models.Model):
    description = Description(null=True)
    number = models.IntegerField()

    class Meta:
        app_label = "converter_columns"


class Line(models.Model):
    item = models.ForeignKey(Item, on_delete=models.CASCADE)

    class Meta:
        app_label = "converter_columns"


class Shipment(models.Model):
    line = models.OneToOneField(Line, null=True, on_delete=models.SET_NULL)

    class Meta:
        app_label = "converter_columns"


@pytest.fixture
def postgres(monkeypatch):
    monkeypatch.setattr(_orm_native, "enabled", True)
    monkeypatch.setattr(Item._meta.get_field("description"), "calls", [], raising=False)
    return DatabaseWrapper({"OPTIONS": {}})


def converted_row(compiler, field):
    expressions = [expression for expression, _, _ in compiler.select]
    raw = ["soap" if expr.output_field is field else i for i, expr in enumerate(expressions, 1)]
    row = next(compiler.apply_converters([raw], compiler.get_converters(expressions)))
    info = compiler.klass_info
    if not info or not info.get("related_klass_infos"):
        return row, info
    # Exercise Django's related setters on the actual converted values.
    obj = info["model"]()
    mode = (info["model"].objects.all()._fetch_mode,) if django.VERSION >= (6, 1) else ()
    for populator in get_related_populators(info, compiler.select, "default", *mode):
        populator.populate(row, obj)
    line = obj._state.fields_cache["line"] if type(obj) is Shipment else obj
    item = line._state.fields_cache["item"]
    assert item.description == "loaded soap"
    return row, info["select_fields"], item.pk, item.description


@pytest.mark.parametrize(
    "queryset",
    [
        lambda: Item.objects.distinct("description"),
        lambda: Item.objects.order_by("-description", "number").distinct("description", "number"),
        lambda: Item.objects.values("description").order_by("description").distinct("description"),
        lambda: Line.objects.select_related("item").filter(item__description__isnull=False),
        lambda: (
            Line.objects.select_related("item")
            .defer("item__number")
            .filter(item__description__isnull=False, item__number=4)
        ),
        lambda: Line.objects.filter(item__description__isnull=True).values("item__description"),
        lambda: Line.objects.annotate(label=models.Max("item__description")).values("label"),
        lambda: Line.objects.select_related("item").order_by("-item__description").distinct("item__description"),
        lambda: Line.objects.select_related("item").order_by(models.F("item__description").asc(nulls_last=True)),
        lambda: Shipment.objects.select_related("line__item").filter(line__item__description__isnull=True),
        lambda: Shipment.objects.order_by("line__item__description").values("line__item__description"),
    ],
    ids=(
        "distinct",
        "mixed",
        "values",
        "select-related",
        "deferred-related",
        "related-values",
        "related-max",
        "related-distinct",
        "related-f-order",
        "nested-isnull",
        "nested-order",
    ),
)
def test_worker_preserves_selected_converters(postgres, queryset):
    field = Item._meta.get_field("description")
    query = queryset().query
    compiler = query.clone().get_compiler(connection=postgres)
    expected = query.clone().get_compiler(connection=postgres)
    statement = _orm_resolved.compile_statement(compiler, extensions=True)
    assert statement == expected.as_sql()
    assert compiler.select == expected.select
    assert compiler.annotation_col_map == expected.annotation_col_map
    assert field.calls == []
    actual_row = converted_row(compiler, field)
    assert len(field.calls) == 1
    assert field.calls[0][1] is postgres
    assert actual_row == converted_row(expected, field)
    assert "loaded soap" in actual_row[0]
    assert postgres.connection is None


@pytest.mark.parametrize("joined", [False, True])
def test_distinct_resolves_cold_paths_without_loading_values(postgres, monkeypatch, joined):
    qs = Line.objects.distinct("item__description") if joined else Item.objects.distinct("description")
    for model in (Item, Line):
        monkeypatch.delitem(vars(model._meta), "_forward_fields_map", raising=False)
    compiler = qs.query.clone().get_compiler(connection=postgres)
    assert (
        _orm_resolved.compile_statement(compiler, extensions=True)
        == qs.query.get_compiler(connection=postgres).as_sql()
    )


@pytest.mark.parametrize("joined", [False, True])
@pytest.mark.parametrize("hook", ["get_col", "select_format", "get_transform"])
def test_worker_declines_replaced_column_hooks(postgres, monkeypatch, joined, hook):
    qs = (
        Line.objects.select_related("item").filter(item__description__isnull=False)
        if joined
        else Item.objects.distinct("description")
    )
    compiler = qs.query.get_compiler(connection=postgres)
    monkeypatch.setattr(Description, hook, forbidden)
    assert _orm_resolved.compile_statement(compiler, extensions=True) is None


@pytest.mark.parametrize("hook", ["get_path_info", "get_extra_restriction"])
def test_late_join_declines_replaced_relation_hooks(postgres, monkeypatch, hook):
    compiler = Line.objects.distinct("item__description").query.get_compiler(connection=postgres)
    monkeypatch.setattr(Line._meta.get_field("item"), hook, forbidden)
    assert _orm_resolved.compile_statement(compiler, extensions=True) is None


@pytest.mark.parametrize("joined", [False, True])
def test_metadata_permission_does_not_prepare_a_parameter(postgres, joined):
    qs = (
        Line.objects.select_related("item").filter(item__description="soap").order_by("item__description")
        if joined
        else Item.objects.distinct("description").filter(description="soap")
    )
    assert _orm_resolved.compile_statement(qs.query.get_compiler(connection=postgres), extensions=True) is None


@pytest.mark.asyncio
async def test_converter_paths_stay_off_loop(postgres):
    for qs in (
        Item.objects.distinct("description"),
        Line.objects.select_related("item").filter(item__description__isnull=False),
    ):
        compiler = qs.query.get_compiler(connection=postgres)
        assert _orm_resolved.compile_statement(compiler) is None
        assert _orm_resolved.compile_statement(compiler, extensions=True) is None


@pytest.mark.parametrize("joined", [False, True])
def test_distinct_rejects_a_redirected_field_cache(postgres, monkeypatch, joined):
    qs = Line.objects.distinct("item__description") if joined else Item.objects.distinct("description")
    replacement = copy(Item._meta.get_field("description"))
    replacement.get_col = forbidden
    monkeypatch.setitem(Item._meta._forward_fields_map, "description", replacement)
    assert _orm_resolved.compile_statement(qs.query.get_compiler(connection=postgres), extensions=True) is None


def test_late_join_checks_the_cached_path_target(postgres, monkeypatch):
    query = Line.objects.distinct("item__description").query
    relation = Line._meta.get_field("item")
    altered = relation.path_infos[0]._replace(to_opts=Line._meta)
    monkeypatch.setattr(relation, "path_infos", [altered])
    assert _orm_resolved.compile_statement(query.get_compiler(connection=postgres), extensions=True) is None


def test_related_ordering_checks_expression_hooks(postgres, monkeypatch):
    term = models.F("item__description").desc()
    query = Line.objects.order_by(term).query
    monkeypatch.setattr(term, "resolve_expression", forbidden)
    assert _orm_resolved.compile_statement(query.get_compiler(connection=postgres), extensions=True) is None


@pytest.mark.parametrize(("model", "name"), [(Item, "description"), (Line, "item__description")])
def test_default_ordering_retains_all_terms(postgres, monkeypatch, model, name):
    monkeypatch.setattr(model._meta, "ordering", ["-" + name, "pk"])
    query = model.objects.distinct(name).query
    expected = query.clone().get_compiler(connection=postgres).as_sql()
    compiler = query.get_compiler(connection=postgres)
    assert _orm_resolved.compile_statement(compiler, extensions=True) == expected
    assert not query.order_by


def test_cold_related_map_checks_unselected_fields(postgres, monkeypatch):
    class OtherText(models.TextField):
        pass

    class Department(models.Model):
        description = Description()
        notes = OtherText()

        class Meta:
            app_label = "converter_columns"

    class Order(models.Model):
        summary = Description()
        department = models.ForeignKey(Department, on_delete=models.CASCADE)

        class Meta:
            app_label = "converter_columns"

    query = Order.objects.distinct("department__description").query
    expected = query.clone().get_compiler(connection=postgres).as_sql()
    for model in (Order, Department):
        monkeypatch.delitem(vars(model._meta), "_forward_fields_map", raising=False)
    with monkeypatch.context() as patch:
        patch.setattr(OtherText, "name", property(forbidden), raising=False)
        compiler = query.clone().get_compiler(connection=postgres)
        assert _orm_resolved.compile_statement(compiler, extensions=True) is None
    compiler = query.clone().get_compiler(connection=postgres)
    assert _orm_resolved.compile_statement(compiler, extensions=True) == expected
