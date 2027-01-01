"""Compare writes built before interception with Django's PostgreSQL compiler."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import django
import pytest
from django.core.exceptions import EmptyResultSet, FieldError
from django.db import models
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models import Case, Count, F, Max, Q, Subquery, Sum, Value, When, Window, functions
from django.db.models.constants import OnConflict
from django.db.models.lookups import GreaterThan, In
from django.db.models.sql import DeleteQuery, InsertQuery, UpdateQuery

from django_bolt import _orm_native
from django_bolt._orm_resolved import compile_statement, render


class Record(models.Model):
    code = models.CharField(unique=True, max_length=10)
    count = models.IntegerField(db_column="unit count", db_default=5, null=True)
    amount = models.DecimalField(max_digits=9, decimal_places=2, null=True)
    parent = models.ForeignKey("self", on_delete=models.CASCADE, null=True, related_name="+")
    changed = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = "resolved_writes"
        db_table = "write test"


class Blob(models.Model):
    payload = models.BinaryField(null=True)

    class Meta:
        app_label = "resolved_writes"


class Identifier(models.Model):
    token = models.UUIDField()

    class Meta:
        app_label = "resolved_writes"


class Profile(models.Model):
    record = models.OneToOneField(Record, primary_key=True, on_delete=models.CASCADE)
    title = models.CharField(max_length=50)

    class Meta:
        app_label = "resolved_writes"


class Compound(models.Model):
    pk = models.CompositePrimaryKey("record_id", "position")
    record = models.ForeignKey(Record, on_delete=models.CASCADE)
    position = models.IntegerField()
    title = models.CharField(max_length=50)

    class Meta:
        app_label = "resolved_writes"


class ProxyRecord(Record):
    class Meta:
        app_label = "resolved_writes"
        proxy = True


class JsonRow(models.Model):
    field = models.JSONField(null=True)

    class Meta:
        app_label = "resolved_writes"


@pytest.fixture
def postgres(monkeypatch):
    monkeypatch.setattr(_orm_native, "enabled", True)
    return DatabaseWrapper({"OPTIONS": {}})


def compare(query, postgres, returning=()):
    def compiler():
        result = query.clone().get_compiler(connection=postgres)
        if returning:
            result.returning_fields = [Record._meta.get_field(name) for name in returning]
        return result

    try:
        expected = compiler().as_sql()
    except EmptyResultSet:
        with pytest.raises(EmptyResultSet):
            compile_statement(compiler())
    else:
        candidate = compiler()
        actual = compile_statement(candidate)
        assert actual == expected
        # Equality alone masks parameter widths in both scalar and UNNEST arguments.
        assert repr(actual) == repr(expected)
        if returning:
            assert candidate.returning_params == ()
    assert postgres.connection is None


@pytest.mark.parametrize("model", [ProxyRecord, Record])
def test_proxy_and_concrete_batch_share_only_unmodified_descriptors(postgres, monkeypatch, model):
    query = InsertQuery(model)
    query.insert_values(
        [Record._meta.get_field("code")],
        [Record(code="one"), ProxyRecord(code="two"), ProxyRecord(code="three")],
    )
    compare(query, postgres, returning=["id"])

    def unexpected(instance):
        raise AssertionError("proxy descriptor ran")

    monkeypatch.setattr(ProxyRecord, "code", property(unexpected))
    assert compile_statement(query.get_compiler(connection=postgres)) is None


@pytest.mark.parametrize("kind", [UpdateQuery, DeleteQuery])
@pytest.mark.parametrize(
    "condition",
    [
        Q(),
        Q(pk__in=[]),
        ~Q(pk__in=[]),
        Q(pk=5),
        Q(parent__pk=4),
        Q(parent__parent__code="ancestor"),
        Q(parent__code="a") | Q(count=3),
        Q(count__gte=3, code="first") | ~Q(pk__in=[3, 4]),
    ],
)
def test_write_predicate_and_parameter_order(postgres, condition, kind):
    query = Record.objects.filter(condition).query.chain(kind)
    if kind is UpdateQuery:
        query.add_update_values({"count": None, "code": "O'Reilly", "parent_id": 7})
    compare(query, postgres)


@pytest.mark.parametrize("assignments", [{}, {"count": F("count") + 1}, {"count": 3, "amount": Decimal("2.50")}])
def test_update_expressions_and_returning(postgres, assignments):
    query = Record.objects.filter(pk=5).query.chain(UpdateQuery)
    query.add_update_values(assignments)
    returning = ("id", "count") if django.VERSION >= (6, 0) else ()
    compare(query, postgres, returning)


def insert(names, rows, *, conflict=None, raw=False):
    query = InsertQuery(
        Record,
        on_conflict=conflict,
        update_fields=[Record._meta.get_field("count")] if conflict is OnConflict.UPDATE else None,
        unique_fields=[Record._meta.get_field("code")] if conflict is OnConflict.UPDATE else None,
    )
    query.insert_values([Record._meta.get_field(name) for name in names], rows, raw=raw)
    return query


@pytest.mark.parametrize("conflict", [None, OnConflict.IGNORE, OnConflict.UPDATE])
@pytest.mark.parametrize("returning", [(), ("id", "count")])
@pytest.mark.parametrize("size", [1, 3])
def test_insert_and_unnest_preserve_parameter_types(postgres, conflict, returning, size):
    rows = [Record(code=f"row{i}", count=i or None, amount=Decimal("1.25"), parent_id=i or None) for i in range(size)]
    query = insert(("code", "count", "amount", "parent"), rows, conflict=conflict)
    compare(query, postgres, returning)


@pytest.mark.parametrize(
    ("names", "rows"),
    [
        ((), [Record(), Record()]),
        (("count",), [Record()]),
        (("code", "count"), [Record(code="a"), Record(code="b")]),
        (("code", "count"), [Record(code="a"), Record(code="b", count=2)]),
        (("code", "changed"), [Record(code="a")]),
    ],
)
def test_insert_raw_and_database_defaults(postgres, names, rows):
    compare(insert(names, rows, raw=True), postgres, ("id",))


def test_decline_precedes_pre_save_and_preserves_django_validation(postgres):
    class CustomReference(F):
        pass

    obj = Record(code="a", count=CustomReference("count"))
    compiler = insert(("changed", "count"), [obj]).get_compiler(connection=postgres)
    assert compile_statement(compiler) is None
    assert obj.changed is None
    with pytest.raises(ValueError, match=r"F\(\) expressions"):
        render(compiler)


@pytest.mark.parametrize("expression", [F("count"), F("count") + 16, functions.Lower(F("code"))])
def test_invalid_insert_reference_preserves_error_and_pre_save(postgres, expression):
    def invalid():
        obj = Record(code="a", count=expression)
        return obj, insert(("changed", "count"), [obj]).get_compiler(connection=postgres)

    original, reference = invalid()
    obj, candidate = invalid()
    with pytest.raises(ValueError) as expected:
        reference.as_sql()
    with pytest.raises(ValueError) as actual:
        compile_statement(candidate)
    assert str(actual.value) == str(expected.value)
    assert original.changed is not None and obj.changed is not None


def test_auto_now_pre_save(postgres):
    obj = Record(code="a")
    compiler = insert(("code", "changed"), [obj]).get_compiler(connection=postgres)
    sql, params = compile_statement(compiler)[0]
    assert obj.changed is not None
    assert params == ("a", obj.changed)
    assert sql == 'INSERT INTO "write test" ("code", "changed") VALUES (%s, %s)'


@pytest.mark.parametrize("hook", ["pre_save", "get_db_prep_save"])
def test_field_hook_is_left_to_django(monkeypatch, postgres, hook):
    obj = Record(code="a")
    compiler = insert(("changed", "code"), [obj]).get_compiler(connection=postgres)
    original = getattr(models.CharField, hook)
    calls = []

    def custom(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(models.CharField, hook, custom)
    assert compile_statement(compiler) is None
    assert calls == []
    assert obj.changed is None
    compiler.as_sql()
    assert calls == [1]


def test_joined_writes_keep_the_source_query_reusable(postgres):
    query = Record.objects.filter(parent__code="root").query.chain(UpdateQuery)
    query.add_update_values({"count": F("count") + 1})
    before = {name: aliases.copy() for name, aliases in query.table_map.items()}
    compiler = query.get_compiler(connection=postgres)
    statement = compile_statement(compiler)
    assert statement is not None
    assert query.table_map == before
    assert compile_statement(compiler) == statement
    assert compiler.as_sql() == statement


@pytest.mark.parametrize("kind", [UpdateQuery, DeleteQuery])
def test_joined_writes_let_django_apply_a_custom_key_lookup(postgres, monkeypatch, kind):
    class ReplacedIn(In):
        def as_sql(self, compiler, connection):
            return "FALSE", ()

    query = Record.objects.filter(parent__code="root").query.chain(kind)
    if kind is UpdateQuery:
        query.add_update_values({"count": 7})
    compiler = query.get_compiler(connection=postgres)
    monkeypatch.setattr(Record._meta.pk, "instance_lookups", {"in": ReplacedIn}, raising=False)
    assert compile_statement(compiler) is None
    assert compiler.as_sql()[0].endswith(" WHERE FALSE")


def test_failed_adapter_propagates_after_pre_save_without_retry(postgres):
    obj = Record(count="not a number")
    compiler = insert(("changed", "count"), [obj]).get_compiler(connection=postgres)
    with pytest.raises(ValueError, match="expected a number"):
        render(compiler)
    assert obj.changed is not None


@pytest.mark.parametrize("kind", [InsertQuery, UpdateQuery])
def test_binary_field_binding_uses_values_for_batches(postgres, kind):
    if kind is InsertQuery:
        query = InsertQuery(Blob)
        query.insert_values([Blob._meta.get_field("payload")], [Blob(payload=b"\0abc"), Blob(payload=None)])
    else:
        query = Blob.objects.filter(pk=1).query.chain(UpdateQuery)
        query.add_update_values({"payload": b"\0abc"})

    expected = query.clone().get_compiler(connection=postgres).as_sql()
    actual = compile_statement(query.get_compiler(connection=postgres))
    if kind is InsertQuery:
        assert len(actual) == 1
        (expected,), (actual,) = expected, actual
        assert "UNNEST" not in actual[0]
    assert actual[0] == expected[0]
    for got, wanted in zip(actual[1], expected[1], strict=True):
        assert type(got) is type(wanted)
        assert getattr(got, "obj", got) == getattr(wanted, "obj", wanted)


@pytest.mark.parametrize(
    "rows",
    [
        [Record(code="first", amount=functions.Pi())],
        [Record(code=functions.Lower(Value("UPPER")), amount=Decimal("1.25")), Record(code="b", amount=functions.Pi())],
        [Record(code=Value("a"), count=Value(3)), Record(code="b")],
    ],
)
def test_insert_scalar_expressions_are_bound_in_row_order(postgres, rows):
    compare(insert(("code", "count", "amount"), rows), postgres, ("id",))


@pytest.mark.skipif(django.VERSION < (6, 1), reason="Django 6.1 added the UUID functions.")
@pytest.mark.parametrize("version", [170000, 180000])
def test_insert_uuid_functions_respect_the_postgres_version(postgres, version):
    postgres.pg_version = version
    rows = [Identifier(token=functions.UUID4())]
    if version >= 180000:
        rows.append(Identifier(token=functions.UUID7(timedelta(seconds=30))))
    query = InsertQuery(Identifier)
    query.insert_values([Identifier._meta.get_field("token")], rows)
    compare(query, postgres)


def test_insert_expression_hook_is_not_called_on_decline(postgres, monkeypatch):
    obj = Record(amount=functions.Pi())
    compiler = insert(("changed", "amount"), [obj]).get_compiler(connection=postgres)
    calls = []
    original = functions.Pi.resolve_expression

    def custom(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(functions.Pi, "resolve_expression", custom)
    assert compile_statement(compiler) is None
    assert calls == []
    assert obj.changed is None
    assert render(compiler)
    assert calls == [1]


@pytest.mark.parametrize("kind", [UpdateQuery, DeleteQuery])
@pytest.mark.parametrize("model", [Profile, Compound])
@pytest.mark.parametrize("joined", [True, False])
def test_related_and_composite_target_keys(postgres, joined, model, kind):
    condition = Q(record__code="a") if joined else Q(pk=(1, 2) if model is Compound else 1)
    query = model.objects.filter(condition).query.chain(kind)
    if kind is UpdateQuery:
        query.add_update_values({"title": "changed"})
    compare(query, postgres)


@pytest.mark.parametrize("kind", [UpdateQuery, DeleteQuery])
@pytest.mark.parametrize("having", [True, False])
def test_grouped_write_filters_are_inside_the_key_subquery(postgres, having, kind):
    queryset = Record.objects.annotate(matches=Count("parent__code"))
    if having:
        queryset = queryset.filter(matches__gt=0)
    query = queryset.query.chain(kind)
    if kind is UpdateQuery:
        query.add_update_values({"count": F("count") + 1})
        query.clear_select_clause()
    compare(query, postgres)


def test_update_case_with_composite_key(postgres):
    query = Compound.objects.filter(pk__in=[(1, 2), (3, 4)]).query.chain(UpdateQuery)
    query.add_update_values({"title": Case(When(pk=(1, 2), then=Value("a")), default=Value("b"))})
    compare(query, postgres)


def test_proxy_returning_uses_the_concrete_table(postgres):
    query = InsertQuery(ProxyRecord)
    query.insert_values([Record._meta.get_field("code")], [ProxyRecord(code="a")])
    compare(query, postgres, ("id",))


def test_insert_with_a_scalar_subquery(postgres):
    highest = Record.objects.order_by("-count").values("count")[:1]
    query = insert(("code", "count"), [Record(code="a", count=Subquery(highest))])
    compare(query, postgres, ("id",))


@pytest.mark.parametrize(
    "expression",
    [
        Case(When(condition=Value(True), then=Value(3)), default=Value(4)),
        Case(When(GreaterThan(Value(2), Value(1)), then=Value(5)), default=Value(4)),
        models.ExpressionWrapper(Value(3) + Value(7), output_field=models.IntegerField()),
        functions.Cast(GreaterThan(Value(9), Value(2)), models.IntegerField()),
        functions.Cast(~models.Exists(Record.objects.filter(code="x")), models.IntegerField()),
        Case(When(models.Exists(Record.objects.none()), then=Value(3)), default=Value(4)),
    ],
)
def test_insert_conditional_expressions(postgres, expression):
    query = insert(("code", "count"), [Record(code="a", count=expression)])
    compare(query, postgres, ("id",))


@pytest.mark.parametrize("kind", [UpdateQuery, DeleteQuery])
@pytest.mark.parametrize("ranked", [False, True])
def test_joined_write_masks_ranking_and_resolves_distinct_on_the_inner_alias(postgres, kind, ranked):
    source = Record.objects.filter(parent__code="selected")
    if ranked:
        source = source.annotate(rank=Window(functions.RowNumber(), order_by="pk")).filter(rank=1)
    else:
        source = source.distinct("parent__code")
    query = source.query.chain(kind)
    if kind is UpdateQuery:
        query.add_update_values({"count": F("count") + 1})
        query.clear_select_clause()
    query.clear_ordering(force=True)
    compare(query, postgres)


@pytest.mark.parametrize("kind", [UpdateQuery, DeleteQuery])
def test_joined_write_discards_extra_projection_but_keeps_tables_and_predicates(postgres, kind):
    source = Record.objects.filter(parent__code="matching").extra(
        select={"ignored": "%s + 1"},
        select_params=[999],
        tables=[Identifier._meta.db_table],
        where=["%s > 0"],
        params=[1],
    )
    query = source.query.chain(kind)
    if kind is UpdateQuery:
        query.add_update_values({"count": 7})
        query.clear_select_clause()
    compare(query, postgres)


def test_inherited_case_only_resolves_stock_predicates(postgres, monkeypatch):
    field = Record._meta.get_field("code")
    case = Case(When(pk=1, then=Value("first", output_field=field)), output_field=field)
    query = Record.objects.filter(pk__in=[1]).query.chain(UpdateQuery)
    # get_related_updates() hands the ancestor a raw expression, without
    # calling add_update_fields() on this query.
    query.values = [(field, None, functions.Cast(case, output_field=field))]
    compare(query, postgres)
    assert type(case.cases[0].condition) is Q

    class CustomExact(models.Lookup):
        lookup_name = "exact"

        def __init__(self, *args, **kwargs):
            raise AssertionError("Preflight ran an application lookup.")

    monkeypatch.setattr(Record._meta.pk, "instance_lookups", {"exact": CustomExact}, raising=False)
    assert compile_statement(query.get_compiler(connection=postgres)) is None


def test_inherited_update_prepares_earlier_fields_before_reporting_bad_references(postgres):
    query = Record.objects.filter(pk=1).query.chain(UpdateQuery)
    query.values = [
        (Record._meta.get_field("count"), None, "not a number"),
        (Record._meta.get_field("code"), None, F("missing")),
    ]
    with pytest.raises(ValueError) as control:
        query.clone().get_compiler(connection=postgres).as_sql()
    with pytest.raises(ValueError) as native:
        compile_statement(query.get_compiler(connection=postgres))
    assert native.value.args == control.value.args


@pytest.mark.parametrize("kind", [InsertQuery, UpdateQuery])
def test_json_null_is_a_json_value_not_a_sql_null(postgres, kind):
    value = models.expressions.JSONNull() if django.VERSION >= (6, 1) else Value(None, output_field=models.JSONField())
    if kind is UpdateQuery:
        query = JsonRow.objects.filter(pk=8).query.chain(UpdateQuery)
        query.add_update_values({"field": value})
    else:
        query = InsertQuery(JsonRow)
        query.insert_values([JsonRow._meta.get_field("field")], [JsonRow(field=value), JsonRow(field=None)])
    expected = query.clone().get_compiler(connection=postgres).as_sql()
    actual = compile_statement(query.get_compiler(connection=postgres))
    # psycopg Jsonb wrappers compare by identity.
    assert repr(actual) == repr(expected)


@pytest.mark.parametrize("window", [False, True])
def test_invalid_insert_preserves_pre_save_and_field_error(postgres, window):
    def invalid():
        value = Window(Sum(Value(10000))) if window else Max(Value(1))
        obj = Record(count=value)
        compiler = insert(("changed", "count"), [obj]).get_compiler(connection=postgres)
        return obj, compiler

    original, reference = invalid()
    obj, candidate = invalid()
    with pytest.raises(FieldError) as expected:
        reference.as_sql()
    with pytest.raises(FieldError) as actual:
        compile_statement(candidate)
    assert str(actual.value) == str(expected.value)
    assert original.changed is not None and obj.changed is not None
    assert postgres.connection is None


@pytest.mark.parametrize(
    ("model", "name", "expression"),
    [
        (Record, "count", Window(Max("count"), partition_by="code")),
        (Record, "count", Max("count")),
        (Compound, "title", F("pk")),
    ],
)
def test_invalid_update_denies_aggregate_window_and_composite_key(postgres, model, name, expression):
    query = model.objects.all().query.chain(UpdateQuery)
    query.add_update_values({name: expression})
    with pytest.raises(FieldError) as expected:
        query.clone().get_compiler(connection=postgres).as_sql()
    with pytest.raises(FieldError) as actual:
        compile_statement(query.get_compiler(connection=postgres))
    assert str(actual.value) == str(expected.value)
    assert postgres.connection is None


def test_update_adapts_earlier_fields_before_reporting_invalid_window(postgres):
    query = Record.objects.all().query.chain(UpdateQuery)
    query.add_update_values({"count": "invalid", "amount": Window(Max("count"))})
    with pytest.raises(ValueError) as expected:
        query.clone().get_compiler(connection=postgres).as_sql()
    with pytest.raises(ValueError) as actual:
        compile_statement(query.get_compiler(connection=postgres))
    assert str(actual.value) == str(expected.value)
