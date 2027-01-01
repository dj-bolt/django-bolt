"""Check the native SELECT schema without opening a database connection."""

from __future__ import annotations

from functools import wraps
from importlib.util import module_from_spec, spec_from_file_location
from json import JSONDecoder

import django
import pytest
from django.db import models
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.backends.postgresql.compiler import SQLCompiler
from django.db.models import lookups
from django.db.models.expressions import Col
from django.db.models.fields import related_lookups
from django.db.models.sql.query import Query
from django.db.models.sql.where import WhereNode
from django.test.utils import isolate_apps, register_lookup
from psycopg.types.numeric import Int2, Int4, Int8

from django_bolt import _orm_postgres, _orm_rows, _orm_schema
from django_bolt._orm_schema import clear, schema_for
from tests.test_models import Author, BlogPost, Country, Release, Tag, UserProfile


class Stock(models.Model):
    code = models.CharField(max_length=8, primary_key=True, db_column="stock_code")
    warehouse = models.ForeignKey("self", on_delete=models.CASCADE, null=True)
    count = models.PositiveSmallIntegerField()
    last_seen = models.DateTimeField(null=True)
    amount = models.DecimalField(max_digits=7, decimal_places=2)
    active = models.BooleanField()

    class Meta:
        app_label = "orm_schema"
        ordering = ["-last_seen", "pk"]


class CustomKey(models.IntegerField):
    def get_col(self, *args, **kwargs):
        raise AssertionError("The schema check called a field hook.")


class External(models.Model):
    key = CustomKey(primary_key=True)

    class Meta:
        app_label = "orm_schema"


class ExternalLink(models.Model):
    external = models.ForeignKey(External, on_delete=models.CASCADE)

    class Meta:
        app_label = "orm_schema"


class Payload(models.Model):
    data = models.JSONField()
    photo = models.ImageField()
    attachment = models.FileField()

    class Meta:
        app_label = "orm_schema"


class SpecialTag(Tag):
    class Meta:
        app_label = "orm_schema"
        proxy = True


class ChildTag(Tag):
    sequence = models.IntegerField()

    class Meta:
        app_label = "orm_schema"


class Hook:
    def __get__(self, instance, owner):
        raise AssertionError("The schema check bound an application descriptor.")

    def __call__(self, *args, **kwargs):
        raise AssertionError("The schema check called an application hook.")


@pytest.mark.parametrize("model", [Tag, Country, Stock, BlogPost, UserProfile])
def test_cache_only_the_schema_and_empty_query(model):
    schema = schema_for(model)
    assert schema is not None
    assert schema.plan is not None
    assert schema.names == tuple(field.attname for field in model._meta.concrete_fields)
    assert schema.accepts(())
    assert schema_for(model) is schema
    clear()
    assert schema_for(model) is not schema


@pytest.mark.parametrize("model", [Release, External, ExternalLink, SpecialTag, ChildTag])
def test_leave_nonstandard_columns_and_models_with_django(model):
    assert schema_for(model) is None


@isolate_apps()
def test_schema_eviction_preserves_live_queries_and_rebinds_parameters():
    def table(i):
        meta = type("Meta", (), {"app_label": "schema_cache"})
        attrs = {"__module__": __name__, "Meta": meta, "cost": models.IntegerField()}
        return type(f"Item{i}", (models.Model,), attrs)

    clear()
    try:
        first, second = table(0), table(1)
        active, evicted = schema_for(first), schema_for(second)
        saved = evicted.plan.filter(models.Q, (), {"cost": 41}, False)
        for i in range(2, 128):
            assert schema_for(table(i)) is not None
        assert schema_for(first) is active
        assert schema_for(table(128)) is not None
        assert schema_for(first) is active
        replacement = schema_for(second)
        assert replacement is not evicted
        other = replacement.plan.filter(models.Q, (), {"cost": 42}, False)
        sql, params = saved.compile("all", (Int2, Int4, Int8))
        assert other.compile("all", (Int2, Int4, Int8)) == (sql, (42,))
        assert params == (41,) and type(params[0]) is Int4
    finally:
        clear()


@isolate_apps()
def test_models_with_the_same_field_classes_check_live_hooks_independently(monkeypatch):
    class Product(models.Model):
        cost = models.IntegerField()

        class Meta:
            app_label = "schema_cache"

    class Order(models.Model):
        total = models.IntegerField()

        class Meta:
            app_label = "schema_cache"

    product, order = schema_for(Product), schema_for(Order)
    try:
        assert product.accepts(()) and order.accepts(())
        with monkeypatch.context() as patch:
            patch.setitem(vars(Product._meta.get_field("cost")), "get_col", Hook())
            assert not product.accepts(()) and order.accepts(())
        with monkeypatch.context() as patch:
            patch.setattr(models.IntegerField, "get_col", Hook())
            assert not product.accepts(()) and not order.accepts(())
        with monkeypatch.context() as patch:
            patch.setattr(models.IntegerField, "pre_save", Hook())
            assert not product.write_checks.unchanged() and not order.write_checks.unchanged()
        assert product.accepts(()) and order.accepts(())
        assert product.write_checks.unchanged() and order.write_checks.unchanged()
    finally:
        clear()


def test_partial_schema_excludes_columns_that_need_django(monkeypatch):
    clear()
    try:
        field = Payload._meta.get_field("data")
        ordinary = schema_for(Payload)
        assert ordinary.accepts(()) and ordinary.names == ("id", "data", "photo", "attachment")
        assert ordinary.conversions == {"data": field}
        for key in ("data", "photo", "attachment"):
            assert ordinary.plan.project((key,)) is not None
            assert ordinary.plan.order_by((key,)) is not None
        # A custom decoder invalidates an existing full plan. A subsequent
        # schema can still use all the columns that don't require that decoder.
        monkeypatch.setattr(field, "decoder", JSONDecoder)
        assert not ordinary.accepts(())
        clear()
        schema = schema_for(Payload)
        assert schema.accepts(()) and not schema.names
        assert schema.plan.project(("pk", "photo", "attachment")) is not None
        assert schema.plan.project(("data",)) is None
        assert schema.plan.order_by(("data",)) is None
        assert schema.plan.filter(models.Q, (), {"data": None}, False) is None
        assert schema.plan.filter(models.Q, (), {"data__isnull": True}, False) is None
    finally:
        clear()


def test_ordinary_lookups_on_local_columns():
    schema = schema_for(Stock)
    assert schema.names == ("code", "warehouse_id", "count", "last_seen", "amount", "active")
    for name in ("exact", "lt", "lte", "gt", "gte", "in", "isnull"):
        assert schema.accepts(((0, name), (1, name), (2, name)))
    for name in ("range", "contains", "startswith", "endswith", "iexact", "icontains", "istartswith", "iendswith"):
        assert schema.accepts(((0, name),))
        assert not schema.accepts(((1, name),))


@pytest.mark.parametrize("on_class", [False, True])
def test_lookup_registry_changes_after_warmup(on_class):
    class CustomExact(models.Lookup):
        lookup_name = "exact"

        def __init__(self, *args, **kwargs):
            raise AssertionError("The schema check instantiated a lookup.")

    schema = schema_for(Tag)
    lookup = ((1, "exact"),)
    assert schema.accepts(lookup)
    with register_lookup(models.CharField if on_class else Tag._meta.get_field("name"), CustomExact):
        assert not schema.accepts(lookup)
        assert not schema.can_filter(lookup)
        assert schema.accepts(((1, "in"),))
    assert schema.accepts(lookup)


def test_django_merged_lookup_dictionary_controls_cached_filters(monkeypatch):
    field = Tag._meta.get_field("name")
    schema = schema_for(Tag)
    lookup = ((1, "exact"),)
    assert schema.can_filter(lookup)
    assert schema.accepts(lookup)
    # Some libraries modify the dictionary Django returns from get_lookups().
    monkeypatch.setitem(field.get_lookups(), "exact", lookups.LessThan)
    assert field.get_lookup("exact") is lookups.LessThan
    assert not schema.can_filter(lookup)
    assert not schema.accepts(lookup)
    assert field in schema.changed_lookups(lookup)


def test_substituting_another_django_lookup_changes_semantics(monkeypatch):
    schema = schema_for(Tag)
    field = Tag._meta.get_field("name")
    assert schema.accepts(((1, "exact"),))
    monkeypatch.setattr(field, "instance_lookups", {"exact": lookups.LessThan}, raising=False)
    assert not schema.accepts(((1, "exact"),))


@pytest.mark.parametrize(
    ("name", "owner", "attribute", "replacement"),
    [
        ("exact", lookups.Exact, "lookup_name", "lt"),
        ("exact", lookups.Exact, "prepare_rhs", False),
        ("exact", lookups.Exact, "get_prep_lhs", Hook()),
        ("exact", lookups.Exact, "can_use_none_as_rhs", True),
        ("in", lookups.In, "rhs_is_direct_value", Hook()),
        ("in", lookups.In, "resolve_expression_parameter", Hook()),
        ("range", lookups.Range, "resolve_expression_parameter", Hook()),
        ("range", lookups.Range, "get_db_prep_lookup_value_is_iterable", False),
        ("contains", lookups.PatternLookup, "param_pattern", "%s%%"),
        ("startswith", lookups.StartsWith, "param_pattern", "%%%s"),
        *([("contains", lookups.PatternLookup, "is_simple_lookup", Hook())] if django.VERSION >= (6, 1) else []),
    ],
)
def test_lookup_parameter_overrides(monkeypatch, name, owner, attribute, replacement):
    lookup = ((1, name),)
    schema = schema_for(Tag)
    assert schema.can_filter(lookup)
    assert schema.accepts(lookup)
    monkeypatch.setattr(owner, attribute, replacement)
    assert not schema.can_filter(lookup)
    assert not schema.accepts(lookup)
    assert schema.accepts(((1, "gt"),))
    assert not _fresh_schema().schema_for(Tag).accepts(lookup)


@pytest.mark.parametrize(
    ("owner", "name"),
    [
        (Query, "_get_col"),
        (models.CharField, "merge_dicts"),
        (SQLCompiler, "as_sql"),
        (SQLCompiler, "compile"),
        (WhereNode, "as_postgresql"),
        (Col, "as_postgresql"),
        (models.Expression, "as_postgresql"),
        (models.OrderBy, "as_sql"),
        (models.CharField, "get_lookup"),
        (models.CharField, "as_postgresql"),
        (models.CharField, "get_prep_value"),
        (models.Field, "get_db_converters"),
        (models.TextField, "from_db_value"),
        (lookups.Exact, "as_postgresql"),
        (lookups.Exact, "process_rhs"),
        (lookups.IntegerFieldExact, "as_sql"),
        (lookups.IsNull, "as_postgresql"),
        (related_lookups.RelatedExact, "as_postgresql"),
    ],
)
def test_class_changes_do_not_bind_descriptors(monkeypatch, owner, name):
    schema = schema_for(BlogPost)
    lookups = ((0, "exact"), (1, "exact"), (3, "exact"), (1, "isnull"))
    assert schema.accepts(lookups)
    monkeypatch.setattr(owner, name, Hook(), raising=False)
    assert not schema.accepts(lookups)


@pytest.mark.parametrize(
    "name", ["get_db_prep_value", "get_col", "get_lookup", "get_lookups", "from_db_value", "select_format"]
)
def test_recheck_instance_hooks_even_on_a_cache_hit(monkeypatch, name):
    schema = schema_for(Tag)
    field = Tag._meta.get_field("name")
    assert schema.accepts(((1, "exact"),))
    monkeypatch.setitem(vars(field), name, Hook())
    assert not schema.accepts(((1, "exact"),))


def test_recheck_foreign_key_target(monkeypatch):
    schema = schema_for(BlogPost)
    assert schema.accepts(((3, "in"),))
    monkeypatch.setitem(vars(Author._meta.pk), "get_db_prep_value", Hook())
    assert not schema.accepts(((3, "in"),))


@pytest.mark.parametrize("name", ["as_postgresql", "get_db_converters", "output_field", "target"])
def test_recheck_the_cached_column(monkeypatch, name):
    schema = schema_for(Stock)
    col = Stock._meta.pk.cached_col
    assert schema.accepts(())
    monkeypatch.setitem(vars(col), name, Hook())
    assert not schema.accepts(())


def test_recheck_the_database_columns_and_default_order(monkeypatch):
    schema = schema_for(Stock)
    assert schema.accepts(())
    with monkeypatch.context() as patch:
        patch.setattr(Stock._meta, "db_table", "another_table")
        assert not schema.accepts(())
    with monkeypatch.context() as patch:
        patch.setattr(Stock._meta.pk, "column", "another_key")
        assert not schema.accepts(())
    with monkeypatch.context() as patch:
        patch.setattr(Stock._meta.get_field("last_seen"), "null", False)
        assert not schema.accepts(())
    Stock._meta.ordering.append("amount")
    try:
        assert not schema.accepts(())
    finally:
        Stock._meta.ordering.pop()
    assert schema.accepts(())


def test_filter_checks_only_the_columns_in_the_predicate(monkeypatch):
    schema = schema_for(BlogPost)
    assert schema.can_filter(((3, "in"),))
    monkeypatch.setitem(vars(Author._meta.pk), "get_prep_value", Hook())
    assert not schema.can_filter(((3, "in"),))
    assert schema.can_filter(((1, "exact"),))
    assert not schema.accepts(((1, "exact"),))


@pytest.mark.parametrize(
    ("owner", "name"),
    [
        (models.CharField, "get_col"),
        (models.CharField, "get_lookup"),
        (models.CharField, "to_python"),
        (models.Field, "get_lookup"),
        (lookups.Exact, "as_postgresql"),
        (lookups.Lookup, "get_prep_lookup"),
        (models.Expression, "as_postgresql"),
    ],
)
def test_recheck_class_hooks_before_deferring_a_filter(monkeypatch, owner, name):
    schema = schema_for(Tag)
    assert schema.can_filter(((1, "exact"),))
    monkeypatch.setattr(owner, name, Hook(), raising=False)
    assert not schema.can_filter(((1, "exact"),))


def test_foreign_key_target_check_does_not_read_an_unknown_model(monkeypatch):
    class Unknown:
        def __getattribute__(self, name):
            raise AssertionError("The foreign key check read an application attribute.")

    schema = schema_for(BlogPost)
    assert schema.accepts(((3, "exact"),))
    monkeypatch.setitem(vars(Author._meta.pk), "model", Unknown())
    assert not schema.accepts(((3, "exact"),))


def test_native_plan_uses_django_columns_and_parameter_types():
    schema = schema_for(Stock)
    params = {"pk": "A", "count__gt": 1, "last_seen": None, "warehouse_id__in": ["A", "B"]}
    plan = schema.plan.filter(models.Q, (), params, False)
    assert schema.can_filter(plan.lookups())
    assert schema.accepts(plan.lookups())
    sql, bound = plan.compile("all", (Int2, Int4, Int8))
    compiler = Stock.objects.filter(**params).query.get_compiler(connection=DatabaseWrapper({"OPTIONS": {}}))
    assert (sql, bound) == compiler.as_sql()
    assert type(bound[0]) is Int2
    assert schema.plan.lookups() == ()
    assert schema.plan.filter(models.Q, (), {"count": -1}, False) is None


def test_do_not_inspect_a_field_through_a_replaced_attribute_hook(monkeypatch):
    def get_attribute(self, name):
        raise AssertionError("The schema check read a field through an override.")

    clear()
    try:
        with monkeypatch.context() as patch:
            patch.setattr(models.CharField, "__getattribute__", get_attribute)
            schema = schema_for(Tag)
            assert schema is None or not schema.accepts(())
    finally:
        clear()


def test_foreign_key_target_must_belong_to_its_model(monkeypatch):
    schema = schema_for(BlogPost)
    assert schema.can_filter(((3, "in"),))
    monkeypatch.setitem(vars(Author._meta.pk), "model", Tag)
    assert not schema.can_filter(((3, "in"),))
    assert not schema.accepts(((3, "in"),))


def _fresh_schema():
    # Load the guards in isolation so no other query sees this test's configuration.
    spec = spec_from_file_location("django_bolt._fresh_schema", _orm_schema.__file__)
    fresh = module_from_spec(spec)
    spec.loader.exec_module(fresh)
    return fresh


def test_a_hook_can_predate_the_first_import(monkeypatch):
    @wraps(models.CharField.get_prep_value)
    def prepare(*args):
        raise AssertionError("The schema check ran a replacement method.")

    monkeypatch.setattr(models.CharField, "get_prep_value", prepare)
    schema = _fresh_schema().schema_for(Tag)
    assert not schema.can_filter(((1, "exact"),))
    assert not schema.accepts(((1, "exact"),))


@pytest.fixture
def postgres():
    _orm_postgres.clear()
    wrapper = DatabaseWrapper({"OPTIONS": {}})
    assert _orm_postgres.integer_adapters(wrapper, ()) == (Int2, Int4, Int8)
    try:
        yield wrapper
    finally:
        _orm_postgres.clear()


@pytest.mark.parametrize(
    ("part", "name"),
    [
        ("ops", "compiler"),
        ("ops", "quote_name"),
        ("ops", "lookup_cast"),
        ("ops", "prep_for_like_query"),
        ("ops", "get_db_converters"),
        ("ops", "adapt_integerfield_value"),
        ("ops", "adapt_datefield_value"),
        ("ops", "adapt_datetimefield_value"),
        ("ops", "adapt_timefield_value"),
        ("ops", "adapt_decimalfield_value"),
        *([("ops", "adapt_durationfield_value")] if django.VERSION >= (6, 1) else []),
        ("ops", "integer_field_range"),
        ("ops", "max_in_list_size"),
        ("ops", "conditional_expression_supported_in_where_clause"),
        ("features", "interprets_empty_strings_as_nulls"),
        ("features", "has_native_duration_field"),
        *([("features", "pattern_lookup_needs_param_pattern")] if django.VERSION >= (6, 1) else []),
    ],
)
def test_backend_guard_does_not_bind_overrides(postgres, monkeypatch, part, name):
    obj = getattr(postgres, part)
    with monkeypatch.context() as patch:
        patch.setattr(type(obj), name, Hook())
        assert _orm_postgres.integer_adapters(postgres, ()) is None
    assert _orm_postgres.integer_adapters(postgres, ()) == (Int2, Int4, Int8)
    monkeypatch.setitem(vars(obj), name, Hook())
    assert _orm_postgres.integer_adapters(postgres, ()) is None


def test_check_only_the_operators_django_uses(postgres, monkeypatch):
    class Operator:
        def __eq__(self, other):
            raise AssertionError("The guard compared a custom SQL operator.")

    monkeypatch.setitem(postgres.operators, "exact", Operator())
    assert _orm_postgres.integer_adapters(postgres, ((1, "exact"),)) is None
    assert _orm_postgres.integer_adapters(postgres, ((1, "startswith"), (0, "in"))) == (Int2, Int4, Int8)
    monkeypatch.setitem(postgres.operators, "startswith", "ILIKE %s")
    assert _orm_postgres.integer_adapters(postgres, ((1, "startswith"),)) is None
    monkeypatch.setitem(vars(postgres), "operators", Hook())
    assert _orm_postgres.integer_adapters(postgres, ()) is None


@pytest.mark.parametrize(
    "field",
    [
        "SmallIntegerField",
        "IntegerField",
        "BigIntegerField",
        "PositiveSmallIntegerField",
        "PositiveIntegerField",
        "PositiveBigIntegerField",
    ],
)
def test_recheck_the_integer_adapter_mapping(postgres, monkeypatch, field):
    monkeypatch.setitem(postgres.ops.integerfield_type_map, field, Hook())
    assert _orm_postgres.integer_adapters(postgres, ((1, "exact"),)) is None


def test_recheck_the_integer_ranges(postgres, monkeypatch):
    monkeypatch.setitem(postgres.ops.integer_field_ranges, "AutoField", (1, 10))
    assert _orm_postgres.integer_adapters(postgres, ((0, "exact"),)) is None


def test_reject_unknown_backend_objects_without_reading_attributes(postgres, monkeypatch):
    class Unknown:
        def __getattribute__(self, name):
            raise AssertionError("The backend guard read an unknown object.")

    assert _orm_postgres.integer_adapters(Unknown(), ()) is None
    for name in ("ops", "features", "Database"):
        with monkeypatch.context() as patch:
            patch.setitem(vars(postgres), name, Unknown())
            assert _orm_postgres.integer_adapters(postgres, ()) is None


@pytest.mark.parametrize("name", ["__new__", "__init__"])
def test_recheck_integer_constructors(postgres, monkeypatch, name):
    monkeypatch.setattr(Int4, name, Hook())
    assert _orm_postgres.integer_adapters(postgres, ((1, "exact"),)) is None


@pytest.mark.parametrize("name", ["__new__", "__init__"])
def test_recheck_integer_constructor_owner(postgres, monkeypatch, name):
    # psycopg 3.3.11 moved __new__ onto a shared base.
    owner = next(base for base in Int4.__mro__ if "__new__" in vars(base))
    with monkeypatch.context() as patch:
        patch.setattr(owner, name, Hook())
        assert _orm_postgres.integer_adapters(postgres, ()) is None
        _orm_postgres.clear()
        assert _orm_postgres.integer_adapters(postgres, ()) is None
    assert _orm_postgres.integer_adapters(postgres, ()) == (Int2, Int4, Int8)


def test_preexisting_integer_override_cannot_become_the_default(postgres, monkeypatch):
    monkeypatch.setattr(Int4, "__new__", staticmethod(Hook()))
    clear()
    assert _orm_postgres.integer_adapters(postgres, ((1, "exact"),)) is None


@pytest.mark.parametrize("name", ['quoted"name', "unbound%name", "nul\x00name", "bad\ud800name"])
def test_defer_unsupported_sql_identifiers_to_django(monkeypatch, name):
    clear()
    try:
        monkeypatch.setattr(Tag._meta, "db_table", name)
        assert schema_for(Tag) is None
    finally:
        clear()


class LookupTarget(models.Model):
    exact = models.IntegerField(null=True)
    isnull = models.BooleanField(null=True)

    class Meta:
        app_label = "orm_schema"


class LookupSource(models.Model):
    link = models.ForeignKey(LookupTarget, null=True, on_delete=models.CASCADE)

    class Meta:
        app_label = "orm_schema"


@pytest.mark.parametrize(("key", "value"), [("link__exact", 1), ("link_id__isnull", False)])
def test_related_field_names_take_precedence_over_lookup_names(key, value):
    kwargs = {key: value}
    query = LookupSource.objects.filter(**kwargs).query
    assert any(join.table_name == LookupTarget._meta.db_table for join in query.alias_map.values())
    schema = schema_for(LookupSource)
    plan = schema.plan.filter(models.Q, (), kwargs, False)
    assert not schema.can_filter(plan.lookups())
    assert not schema.accepts(plan.lookups())


@pytest.mark.parametrize("owner", ["field", "column"])
def test_live_schema_guard_never_calls_custom_mapping_hooks(monkeypatch, owner):
    class Hooks(dict):
        def get(self, *args):
            raise AssertionError("Read through a custom mapping")

    field = Tag._meta.get_field("name")
    schema = schema_for(Tag)
    obj = field if owner == "field" else field.cached_col
    assert schema.accepts(((1, "exact"),))
    with monkeypatch.context() as patch:
        patch.setattr(obj, "__dict__", Hooks(vars(obj)))
        assert not schema.accepts(((1, "exact"),))
        assert not schema.can_filter(((1, "exact"),))
    assert schema.accepts(((1, "exact"),))


@pytest.mark.parametrize("stage", ["schema", "cached", "rows"])
def test_json_guards_do_not_call_custom_mapping_hooks(monkeypatch, stage):
    class Hooks(dict):
        def get(self, *args):
            raise AssertionError("Read through a custom mapping")

    field = Payload._meta.get_field("data")
    schema = schema_for(Payload)
    shape = _orm_rows.with_converters(("data",), ("data",), schema.conversions)
    assert schema.accepts(())
    monkeypatch.setattr(field, "__dict__", Hooks(vars(field)))
    if stage == "schema":
        clear()
        try:
            assert not schema_for(Payload).names
        finally:
            clear()
    elif stage == "cached":
        assert not schema.accepts(())
    else:
        assert shape.decode([("{}",)], "default", True) is None


def test_json_decoder_descriptor_installed_during_fetch(monkeypatch):
    queryset = Payload.objects.values("data")
    schema = schema_for(Payload)
    assert schema.accepts(())
    shape = _orm_rows.with_converters(("data",), ("data",), schema.conversions)
    seen = []

    def decoder(field):
        seen.append(field)
        return JSONDecoder

    monkeypatch.setattr(models.JSONField, "decoder", property(decoder), raising=False)
    rows = [('{"value": 7}',)]
    assert _orm_rows.native_rows(queryset, shape, rows, "default", defer_hooks=True) is None
    assert not seen
    assert _orm_rows.native_rows(queryset, shape, rows, "default") == [{"data": {"value": 7}}]
    assert seen == [Payload._meta.get_field("data")]


@pytest.mark.parametrize(
    ("model", "field_type"),
    [(Stock, models.CharField), (Stock, models.ForeignKey), (Payload, models.FileField), (Payload, models.JSONField)],
)
def test_field_access_hook_installed_during_fetch(monkeypatch, model, field_type):
    queryset = model.objects.all()
    schema = schema_for(model)
    assert schema.accepts(()) and _orm_rows.native_supported(queryset, schema.names)
    shape = _orm_rows.with_converters(schema.names, schema.names, schema.conversions)
    rows = [(None,) * len(schema.names)]

    def getattribute(field, name):
        if name == "__dict__":
            raise AssertionError("The row guard called an application hook.")
        return object.__getattribute__(field, name)

    monkeypatch.setattr(field_type, "__getattribute__", getattribute)
    assert _orm_rows.native_rows(queryset, shape, rows, "default", defer_hooks=True) is None
    assert type(_orm_rows.native_rows(queryset, shape, rows, "default")[0]) is model


def test_live_schema_guard_tracks_replaced_field_and_column_dicts(monkeypatch):
    field = Tag._meta.get_field("name")
    schema = schema_for(Tag)
    lookups = ((1, "exact"),)
    assert schema.accepts(lookups)
    for obj, name in ((field, "get_col"), (field.cached_col, "as_sql")):
        with monkeypatch.context() as patch:
            patch.setattr(obj, "__dict__", vars(obj) | {name: Hook()})
            assert not schema.accepts(lookups)
            assert not schema.can_filter(lookups)
        assert schema.accepts(lookups)


def test_live_schema_guard_rejects_replaced_column_hooks(monkeypatch):
    schema = schema_for(Tag)
    lookups = ((1, "exact"),)
    assert schema.accepts(lookups)
    with monkeypatch.context() as patch:
        patch.setattr(Col, "__getattribute__", Hook())
        assert not schema.accepts(lookups)
        assert not schema.can_filter(lookups)
    assert schema.accepts(lookups)


def test_schema_construction_avoids_custom_metadata_dicts(monkeypatch):
    class Hooks(dict):
        def get(self, *args):
            raise AssertionError("Read through a custom mapping")

    opts = Stock._meta
    fk = opts.get_field("warehouse")
    for obj in (opts, opts.pk, fk, fk.remote_field):
        schema = schema_for(Stock)
        assert schema.accepts(())
        try:
            with monkeypatch.context() as patch:
                patch.setattr(obj, "__dict__", Hooks(vars(obj)))
                assert not schema.accepts(())
                clear()
                assert schema_for(Stock) is None
        finally:
            clear()


@isolate_apps()
def test_native_projection_omits_custom_scalar_without_probing_its_hooks(monkeypatch):
    class Prices(models.Model):
        custom = CustomKey()
        regular = models.IntegerField()

        class Meta:
            app_label = "orm_schema"

    field = Prices._meta.get_field("custom")
    clear()
    try:
        partial = schema_for(Prices)
        assert partial is not None and partial.accepts(()) and not partial.names
        assert partial.plan.project(("pk", "regular")) is not None
        assert partial.plan.project(("custom",)) is None
        assert partial.plan.order_by(("custom",)) is None
        assert partial.plan.filter(models.Q, (), {"custom": 2}, False) is None
        with monkeypatch.context() as patch:
            patch.setattr(CustomKey, "__getattribute__", Hook())
            assert not partial.accepts(())
            clear()
            assert schema_for(Prices) is None
        with monkeypatch.context() as patch:
            patch.setattr(field, "is_relation", True)
            assert not partial.accepts(())
            clear()
            assert schema_for(Prices) is None
    finally:
        clear()


def test_live_schema_guard_does_not_probe_a_custom_model_namespace(monkeypatch):
    class Hooks(dict):
        def get(self, *args):
            raise AssertionError("The guard queried an application mapping.")

    schema = schema_for(Tag)
    assert schema.accepts(())
    base = type(Tag)
    original = base.__getattribute__

    def getattribute(model, name):
        if model is Tag and name == "__dict__":
            return Hooks()
        return original(model, name)

    with monkeypatch.context() as patch:
        patch.setattr(base, "__getattribute__", getattribute)
        assert not schema.accepts(())
    assert schema.accepts(())
