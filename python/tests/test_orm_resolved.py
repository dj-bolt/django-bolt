"""Compare the SQL and hydration contract of prebuilt PostgreSQL queries."""

from __future__ import annotations

import pytest
from django.contrib.postgres.lookups import Unaccent
from django.core.exceptions import FieldError
from django.db import NotSupportedError, models
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models import Count, F, Q
from django.db.models.sql import Query
from django.db.models.sql.query import ExplainInfo
from django.db.models.sql.subqueries import UpdateQuery
from django.db.transaction import TransactionManagementError
from django.test.utils import isolate_apps, register_lookup

from django_bolt import _orm_native, _orm_resolved

from .test_orm_differential import Item


@pytest.fixture
def entries(monkeypatch):
    monkeypatch.setattr(_orm_native, "enabled", True)
    with isolate_apps("tests"):

        class Node(models.Model):
            active = models.BooleanField(null=True)
            number = models.IntegerField(null=True)
            parent = models.ForeignKey("self", on_delete=models.CASCADE, null=True, related_name="children")

            class Meta:
                app_label = "tests"
                db_table = "tree node"

        yield Node.objects.all()


def check(queryset, *, leased=False):
    db = DatabaseWrapper({"OPTIONS": {}})
    if leased:
        db.get_autocommit = lambda: False
    original = queryset.query
    # Keep the reference query independent. Query.clone() normally shares
    # the per-table alias lists until SQL compilation finishes.
    control = original.clone()
    control.table_map = {table: aliases.copy() for table, aliases in original.table_map.items()}
    stock = control.get_compiler(connection=db)
    expected, args = stock.as_sql()
    compiler = original.get_compiler(connection=db)
    statement = _orm_resolved.compile_statement(compiler, leased=leased)
    assert statement is not None
    sql, params = statement
    assert sql == expected
    assert params == tuple(args)
    assert list(map(type, params)) == list(map(type, args))
    assert compiler.col_count == stock.col_count
    assert compiler.has_extra_select is stock.has_extra_select
    assert compiler.annotation_col_map == stock.annotation_col_map
    assert [c[0] for c in compiler.select] == [c[0] for c in stock.select]
    assert [c[2] for c in compiler.select] == [c[2] for c in stock.select]
    assert original.alias_refcount == control.alias_refcount
    assert original.table_map == control.table_map
    assert list(original.alias_map) == list(control.alias_map)
    assert db.connection is None


@pytest.mark.parametrize("left", [Q(parent__active=True), Q(children__active=True)])
@pytest.mark.parametrize("right", [Q(children__active=False), Q(children__number__isnull=True)])
def test_correlated_exclusion_preserves_external_aliases(entries, left, right):
    qs = entries.filter((left | ~right) & (Q(active=False) | right))
    check(qs.values_list("id", "number"))
    check(qs.order_by("id").values_list("id", "parent__number"))


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"nowait": True},
        {"skip_locked": True},
        {"no_key": True, "of": ("self",)},
        {"no_key": True, "skip_locked": True, "of": ("self", "parent")},
    ],
)
def test_locks_only_compile_for_a_leased_transaction(entries, options):
    qs = entries.filter(parent__active=True).select_related("parent").order_by("id").select_for_update(**options)[:3]
    db = DatabaseWrapper({"OPTIONS": {}})
    assert _orm_resolved.compile_statement(qs.query.get_compiler(connection=db)) is None
    assert db.connection is None
    check(qs, leased=True)


def test_invalid_lock_targets_leave_original_compiler_untouched(entries):
    db = DatabaseWrapper({"OPTIONS": {}})
    compiler = entries.select_related("parent").select_for_update(of=("missing",)).query.get_compiler(connection=db)
    db.get_autocommit = lambda: False
    aliases = compiler.query.alias_refcount.copy()
    with pytest.raises(FieldError) as stock:
        compiler.query.clone().get_compiler(connection=db).as_sql()
    with pytest.raises(FieldError) as native:
        _orm_resolved.compile_statement(compiler, leased=True)
    assert native.value.args == stock.value.args
    assert compiler.select is None
    assert compiler.query.alias_refcount == aliases
    assert db.connection is None


def test_grouping_and_derived_columns_after_a_join(entries):
    qs = entries.annotate(score=F("parent__number") + F("number"))
    check(qs.values("score").annotate(n=Count("id")).filter(n__gt=1).order_by("-score"))
    check(qs.values("number", "score").order_by("-number", "parent__active").distinct()[1:3])


@pytest.mark.parametrize("keys", [("number", "nUm"), ("nUm", "number")])
@pytest.mark.parametrize("by", ["number", "nUm"])
def test_distinct_on_duplicate_expression_and_mixed_case_annotation(entries, keys, by):
    qs = entries.annotate(nUm=F("number")).values_list(*keys).distinct(by)
    check(qs.order_by(by))
    check(qs.order_by(F(by).desc(nulls_last=True)))


def test_distinct_on_hidden_alias_raises_before_dispatch(entries):
    qs = entries.alias(total=F("number") + 1).distinct("total")
    db = DatabaseWrapper({"OPTIONS": {}})
    compiler = qs.query.get_compiler(connection=db)
    with pytest.raises(FieldError, match="Cannot resolve keyword 'total'"):
        _orm_resolved.compile_statement(compiler)
    assert db.connection is None


def test_extra_ordering_and_hidden_parameterized_expression(entries):
    check(entries.extra(order_by=["-tree node.number"]))
    qs = entries.extra(select={"adjusted": "number + %s"}, select_params=[10], order_by=["adjusted"])
    check(qs.values_list("id"))
    check(qs.values_list("adjusted", "id"))
    check(entries.order_by("?"))


def test_order_by_constant_case_uses_version_specific_type_cast(entries):
    expr = models.Case(models.When(pk__in=[], then=models.Value(1)), default=models.Value(0))
    check(entries.order_by(expr.desc(), "pk"))


@pytest.mark.parametrize("plan_format", [None, "XML", "JSON"])
def test_explain_keeps_backend_option_validation(entries, plan_format):
    qs = entries.filter(number=3).order_by("id")[:4]
    qs.query.explain_info = ExplainInfo(plan_format, {"verbose": True})
    check(qs)


@pytest.mark.parametrize(
    "lookup,value",
    [
        ("exact", "café"),
        ("iexact", "åÉ"),
        ("unaccent__endswith", "café_%"),
        ("startswith", F("label")),
        ("icontains", "%_é"),
        ("in", ["à", "ä", None, "à"]),
        ("range", ["é", "ñ"]),
        ("isnull", True),
    ],
)
def test_unaccent_applies_the_transform_to_both_operands(monkeypatch, lookup, value):
    monkeypatch.setattr(_orm_native, "enabled", True)
    with register_lookup(models.TextField, Unaccent):
        check(Item.objects.filter(**{f"label__unaccent__{lookup}": value}))


def test_custom_bilateral_transform_never_runs_on_the_loop(monkeypatch):
    class Custom(Unaccent):
        def as_sql(self, *args, **kwargs):
            raise AssertionError("Custom SQL must stay on the worker")

    monkeypatch.setattr(_orm_native, "enabled", True)
    with register_lookup(models.TextField, Custom):
        qs = Item.objects.filter(label__unaccent="é")
        db = DatabaseWrapper({"OPTIONS": {}})
        assert _orm_resolved.compile_statement(qs.query.get_compiler(connection=db)) is None


def test_unset_meta_ordering_is_an_empty_ordering(entries, monkeypatch):
    monkeypatch.setattr(entries.model._meta, "ordering", None)
    check(entries.filter(active=True))
    check(entries.order_by("number"))


@isolate_apps("tests")
def test_default_select_skips_virtual_scalar_without_authorizing_its_sql(monkeypatch):
    class VirtualNumber(models.IntegerField):
        def get_attname_column(self):
            return self.get_attname(), None

        def db_type(self, connection):
            raise AssertionError("Determining a virtual type during SQL compilation.")

    class Example(models.Model):
        name = models.TextField()
        virtual = VirtualNumber()

        class Meta:
            app_label = "tests"

    monkeypatch.setattr(_orm_native, "enabled", True)
    check(Example.objects.filter(name__contains="a"))
    connection = DatabaseWrapper({"OPTIONS": {}})
    query = Example.objects.values("virtual").query
    assert _orm_resolved.compile_statement(query.get_compiler(connection=connection)) is None


@isolate_apps("tests")
def test_key_preselection_ignores_inactive_parent_values_but_updates_remain_guarded(monkeypatch):
    class Base(models.Model):
        label = models.TextField()

        class Meta:
            app_label = "tests"

    class Derived(Base):
        number = models.IntegerField()

        class Meta:
            app_label = "tests"

    class Unbound:
        def __str__(self):
            raise AssertionError("A key-only SELECT must not adapt parent values.")

    monkeypatch.setattr(_orm_native, "enabled", True)
    db = DatabaseWrapper({"OPTIONS": {}})
    update = Derived.objects.filter(number=1).query.chain(UpdateQuery)
    update.add_update_values({"label": Unbound()})
    assert Base in update.related_updates
    assert _orm_resolved.compile_statement(update.get_compiler(connection=db)) is None
    select = update.chain(Query)
    select.add_fields(["pk"])
    assert select.related_updates
    assert (
        _orm_resolved.compile_statement(select.get_compiler(connection=db))
        == select.clone().get_compiler(connection=db).as_sql()
    )


@pytest.mark.parametrize(
    ("feature", "option"),
    [
        ("autocommit", {}),
        ("supports_select_for_update_with_limit", {"nowait": True}),
        ("has_select_for_update_nowait", {"nowait": True}),
        ("has_select_for_update_skip_locked", {"skip_locked": True}),
        ("has_select_for_update_of", {"of": ("missing",)}),
        ("has_select_for_no_key_update", {"no_key": True}),
    ],
)
def test_row_lock_error_precedence(entries, feature, option):
    db = DatabaseWrapper({"OPTIONS": {}})
    db.get_autocommit = lambda: feature == "autocommit"
    if feature != "autocommit":
        setattr(db.features, feature, False)
    query = entries.select_for_update(**option)[:1].query
    exc = TransactionManagementError if feature == "autocommit" else NotSupportedError
    with pytest.raises(exc) as stock:
        query.clone().get_compiler(connection=db).as_sql()
    with pytest.raises(exc) as native:
        _orm_resolved.compile_statement(query.get_compiler(connection=db), leased=True)
    assert native.value.args == stock.value.args
    assert db.connection is None


@pytest.mark.parametrize("early", [True, False])
@pytest.mark.parametrize("columns", [True, False])
@pytest.mark.parametrize("target", ["self", "parent", "ancestor", "invalid"])
@isolate_apps("tests")
def test_inherited_lock_targets_match_selected_models(monkeypatch, target, early, columns):
    class Base(models.Model):
        name = models.TextField()

        class Meta:
            app_label = "tests"

    class Child(Base):
        value = models.IntegerField()

        class Meta:
            app_label = "tests"

    class Grandchild(Child):
        active = models.BooleanField()

        class Meta:
            app_label = "tests"

    monkeypatch.setattr(_orm_native, "enabled", True)
    db = DatabaseWrapper({"OPTIONS": {}})
    db.get_autocommit = lambda: False
    db.features.for_update_after_from = early
    db.features.select_for_update_of_column = columns
    names = {
        "self": ("self",),
        "parent": ("self", "child_ptr"),
        "ancestor": ("child_ptr__base_ptr", "child_ptr"),
        "invalid": ("bad", "child_ptr__missing", "active"),
    }
    query = Grandchild.objects.filter(active=True).select_for_update(of=names[target]).order_by("pk")[:2].query
    control = query.clone().get_compiler(connection=db)
    compiler = query.get_compiler(connection=db)
    if target == "invalid":
        with pytest.raises(FieldError) as stock:
            control.as_sql()
        with pytest.raises(FieldError) as native:
            _orm_resolved.compile_statement(compiler, leased=True)
        assert native.value.args == stock.value.args
    else:
        assert _orm_resolved.compile_statement(compiler, leased=True) == control.as_sql()
    assert db.connection is None


@pytest.mark.parametrize("key", ["not_a_field", "number", "parent__missing", "parent__number", "children", "parent_id"])
def test_invalid_related_path_keeps_model_specific_choices(entries, key):
    db = DatabaseWrapper({"OPTIONS": {}})
    query = entries.select_related(key).query
    with pytest.raises(FieldError) as stock:
        query.clone().get_compiler(connection=db).as_sql()
    compiler = query.get_compiler(connection=db)
    with pytest.raises(FieldError) as native:
        _orm_resolved.compile_statement(compiler, extensions=True)
    assert native.value.args == stock.value.args
    assert db.connection is None


def test_malformed_inheritance_graph_never_enters_lock_traversal(entries, monkeypatch):
    query = entries.select_for_update(of=("parent",)).query
    db = DatabaseWrapper({"OPTIONS": {}})
    db.get_autocommit = lambda: False
    model = entries.model
    monkeypatch.setattr(model._meta, "parents", {model: model._meta.get_field("parent")})
    compiler = query.get_compiler(connection=db)
    assert not _orm_resolved.can_compile(compiler, leased=True)
    assert _orm_resolved.compile_statement(compiler, leased=True) is None
    # Metadata may also change after the eligibility check on the owning thread.
    assert _orm_resolved.compile_statement(compiler, checked=True, leased=True) is None


def test_joined_column_parameter_containers_are_independent(entries):
    db = DatabaseWrapper({"OPTIONS": {}})
    query = entries.select_related("parent").annotate(extra=models.Value(1)).query
    control = query.clone().get_compiler(connection=db)
    expected = control.as_sql()
    mutable = []
    for _ in range(2):
        compiler = query.clone().get_compiler(connection=db)
        assert _orm_resolved.compile_statement(compiler) == expected
        assert compiler.select == control.select
        for (_, (_, params), _), (_, (_, reference), _) in zip(compiler.select, control.select, strict=True):
            assert type(params) is type(reference)
            if isinstance(params, list):
                mutable.append(params)
    assert len({id(params) for params in mutable}) == len(mutable)
    assert db.connection is None
