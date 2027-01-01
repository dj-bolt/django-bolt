"""PostgreSQL JSON path, operator, and parameter semantics against Django."""

from __future__ import annotations

import json
import warnings

import django
import pytest
from django.db import models
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models import F, Q, Value
from django.db.models.fields.json import KT, DataContains, KeyTextTransform, KeyTransform
from django.db.models.sql import InsertQuery

from django_bolt import _orm_native, _orm_resolved
from django_bolt._orm_eligibility import can_compile_query


class Document(models.Model):
    data = models.JSONField(null=True)
    other = models.JSONField(null=True)
    label = models.CharField(max_length=20)

    class Meta:
        app_label = "resolved_json"


@pytest.fixture
def postgres(monkeypatch):
    monkeypatch.setattr(_orm_native, "enabled", True)
    return DatabaseWrapper({"OPTIONS": {}})


def statement(pair, postgres):
    """Jsonb has identity equality. Compare each adapter, value, and serializer."""
    sql, params = pair
    jsonb = postgres.Database.types.json.Jsonb
    return sql, tuple((type(v), v.obj, v.dumps) if type(v) is jsonb else (type(v), v) for v in params)


def differential(query, postgres):
    # Django may move the RHS path onto a shared HasKey node. Compile
    # natively first and check both a fresh and an already-used query.
    expected = None
    for _ in range(2):
        native = _orm_resolved.compile_statement(query.clone().get_compiler(connection=postgres))
        assert native is not None
        if expected is None:
            expected = query.clone().get_compiler(connection=postgres).as_sql()
        assert statement(native, postgres) == statement(expected, postgres)


@pytest.mark.parametrize(
    "expr",
    [
        Q(data={"dict": [{"value": True}]}),
        Q(data__contains={"nested": 1}),
        Q(data__nested__contains=["a", "b"]),
        Q(data__contained_by={"n": 5}),
        Q(data__contained_by=F("other")),
        Q(data__has_key="000"),
        Q(data__has_any_keys=["123", "other"]),
        Q(data__has_keys=["x", "y"]),
        Q(data__has_key=F("other__d__0__123")),
        Q(data__d__has_key=KeyTransform("target", KeyTransform("1", "other"))),
        Q(data__0__has_key="789"),
        Q(data__0__isnull=False),
        Q(data__d__1__f=None),
        Q(data__item__iexact=None),
        Q(data__item__iexact="Q_"),
        Q(data__item__istartswith=r"a_%\b"),
        Q(data__icontains="a_"),
        Q(data__item__endswith="x"),
        Q(data__item__regex=r"^q") | Q(data__item__iregex="foo"),
        Q(data__in=[{"id": 4}, [1, 2], "three"]),
        Q(data__k__in=[1, None, 1, 2, 4]),
        Q(data__k__in=[F("other__k"), Value(None, models.JSONField())]),
        Q(data__k__gte=F("other__length")),
        Q(data__d__0__lt=1.5),
        Q(data__k__lte=9),
        Q(data__k__gt=3),
        Q(data__k=F("other__k")),
        Q(data__d__0=Value([True, False], models.JSONField())),
        ~Q(data__a__isnull=True),
        ~Q(data__nested__k=None),
    ],
)
def test_json_lookup(postgres, expr):
    differential(Document.objects.filter(expr).query, postgres)


@pytest.mark.parametrize("key", ["-1", "01", " 123 ", "٠", "0_1", "a_%", "'); SELECT '", "x\\y"])
def test_path_parts_are_bound(postgres, key):
    qs = Document.objects.annotate(item=KeyTransform(key, "data"), text=KeyTextTransform(key, "data"))
    differential(qs.values("item", "text").query, postgres)


def test_select_group_and_order_by_json_path(postgres):
    differential(Document.objects.values("data__d__0").annotate(n=models.Count("pk")).order_by("n").query, postgres)
    differential(Document.objects.order_by("-data__nested__key").query, postgres)
    differential(Document.objects.annotate(x=KT("data__nested__0")).values("x").order_by("x").query, postgres)


def test_json_none_and_sql_null_warning(postgres):
    query = Document.objects.filter(Q(data=None) | Q(other__isnull=True)).query
    with warnings.catch_warnings(record=True) as native_warnings:
        warnings.simplefilter("always")
        native = _orm_resolved.compile_statement(query.clone().get_compiler(connection=postgres))
    with warnings.catch_warnings(record=True) as django_warnings:
        warnings.simplefilter("always")
        expected = query.clone().get_compiler(connection=postgres).as_sql()
    assert statement(native, postgres) == statement(expected, postgres)
    assert [(w.category, str(w.message)) for w in native_warnings] == [
        (w.category, str(w.message)) for w in django_warnings
    ]


@pytest.mark.skipif(django.VERSION < (6, 1), reason="Django 6.1 added JSONNull")
def test_json_null_expression(postgres):
    differential(Document.objects.filter(data=models.JSONNull()).query, postgres)
    differential(Document.objects.filter(data__nested=models.JSONNull()).query, postgres)
    differential(Document.objects.filter(data__in=[1, models.JSONNull()]).query, postgres)


def test_iexact_key_rhs(postgres):
    query = Document.objects.filter(data__item__iexact=F("other__item")).query
    if django.VERSION < (6, 0):
        with pytest.raises(TypeError) as expected:
            query.clone().get_compiler(connection=postgres).as_sql()
        with pytest.raises(TypeError) as actual:
            _orm_resolved.compile_statement(query.clone().get_compiler(connection=postgres))
        assert str(actual.value) == str(expected.value)
    else:
        differential(query, postgres)


def test_json_hooks_are_preserved(postgres, monkeypatch):
    query = Document.objects.filter(data__nested__contains={"key": 1}).query
    compiler = query.get_compiler(connection=postgres)
    assert _orm_resolved.compile_statement(compiler) is not None
    for obj, name in (
        (KeyTransform, "preprocess_lhs"),
        (KeyTransform, "postgres_operator"),
        (DataContains, "postgres_operator"),
        (models.JSONField, "get_db_prep_value"),
        (postgres.ops, "adapt_json_value"),
    ):
        with monkeypatch.context() as patch:
            patch.setattr(obj, name, None)
            assert _orm_resolved.compile_statement(compiler) is None


def test_registered_transform_cannot_be_resolved_on_loop(postgres, monkeypatch):
    class Custom(models.Transform):
        lookup_name = "latest"

        def __init__(self, *args, **kwargs):
            raise AssertionError("Application transform must not run.")

    query = Document.objects.order_by("data__latest").query
    assert _orm_resolved.compile_statement(query.clone().get_compiler(connection=postgres)) is not None
    monkeypatch.setitem(models.JSONField.class_lookups, "latest", Custom)
    assert _orm_resolved.compile_statement(query.get_compiler(connection=postgres)) is None


def test_default_projection_only_accepts_custom_codecs_for_sql_generation(postgres, monkeypatch):
    monkeypatch.setattr(Document._meta.get_field("other"), "decoder", json.JSONDecoder)
    query = Document.objects.filter(data__k=1).query
    assert not can_compile_query(query)
    differential(query, postgres)
    for query in (
        Document.objects.filter(other__k=1).query,
        Document.objects.values("other").query,
        Document.objects.order_by("other__k").query,
    ):
        assert _orm_resolved.compile_statement(query.get_compiler(connection=postgres)) is None


@pytest.mark.parametrize("batch_size", [1, 3])
def test_custom_json_codec_is_dormant_only_for_sql_null(postgres, monkeypatch, batch_size):
    class Encoder(json.JSONEncoder):
        def __init__(self, **kwargs):
            raise AssertionError("No custom encoding during SQL generation.")

    field = Document._meta.get_field("other")
    monkeypatch.setattr(field, "encoder", Encoder)
    monkeypatch.setattr(field, "decoder", json.JSONDecoder)

    def insert(last):
        rows = [Document(other=None) for _ in range(batch_size)]
        rows[-1].other = last
        query = InsertQuery(Document)
        query.insert_values([field], rows)
        return query.get_compiler(connection=postgres)

    assert _orm_resolved.compile_statement(insert(None)) == insert(None).as_sql()
    for value in ({"foo": 1}, Value(None, output_field=models.JSONField())):
        assert _orm_resolved.compile_statement(insert(value)) is None
    if django.VERSION >= (6, 1):
        assert _orm_resolved.compile_statement(insert(models.JSONNull())) is None


@pytest.mark.parametrize("version", [150000, 160000])
@pytest.mark.parametrize(
    ("expression", "order"),
    [
        (models.functions.JSONArray("label"), "payload__0"),
        (models.functions.JSONObject(key="label"), "payload__key"),
        (models.functions.JSONArray(models.functions.JSONArray("label")), "-payload__0__0"),
        (models.functions.JSONObject(nested=models.functions.JSONObject(key="label")), "-payload__nested__key"),
        (models.functions.JSONArray(models.functions.JSONObject(key="label")), "-payload__0__key"),
        (models.functions.JSONArray(models.functions.JSONObject(key="label")), F("payload__0__key").asc()),
    ],
)
def test_order_by_json_constructor(postgres, expression, order, version):
    postgres.pg_version = version
    query = Document.objects.annotate(payload=expression).order_by(order).query
    differential(query, postgres)


@pytest.mark.parametrize("layer", ["field", "transform", "expression", "descriptor"])
def test_order_by_json_constructor_hooks_decline(postgres, monkeypatch, layer):
    class Custom(models.Transform):
        lookup_name = "latest"

        def __init__(self, *args, **kwargs):
            raise AssertionError("User transform must not be resolved on the loop.")

    def unexpected(*args):
        raise AssertionError("Reading a user expression descriptor on the loop.")

    postgres.pg_version = 160000
    query = (
        Document.objects.annotate(payload=models.functions.JSONObject(data="data"))
        .order_by("payload__data__latest")
        .query
    )
    assert _orm_resolved.compile_statement(query.clone().get_compiler(connection=postgres)) is not None
    if layer == "expression":
        monkeypatch.setattr(query.annotations["payload"], "get_transform", unexpected)
    elif layer == "descriptor":
        monkeypatch.setattr(models.functions.JSONObject, "output_field", property(unexpected))
    else:
        cls = KeyTransform if layer == "transform" else models.JSONField
        monkeypatch.setitem(cls.class_lookups, "latest", Custom)
    assert _orm_resolved.compile_statement(query.clone().get_compiler(connection=postgres)) is None


def test_insert_raw_sql_json_preserves_serialized_text_and_hooks(postgres, monkeypatch):
    field = Document._meta.get_field("data")
    rows = [Document(data=models.expressions.RawSQL("%s::jsonb", [raw])) for raw in ('{ "a" : 1 }', "[ 1, 2 ]")]
    query = InsertQuery(Document)
    query.insert_values([field], rows)
    expected = query.clone().get_compiler(connection=postgres).as_sql()
    compiler = query.get_compiler(connection=postgres)
    assert _orm_resolved.compile_statement(compiler) == expected

    def unexpected(*args, **kwargs):
        raise AssertionError("A replacement expression resolver ran during SQL rendering.")

    monkeypatch.setattr(models.expressions.RawSQL, "resolve_expression", unexpected)
    assert _orm_resolved.compile_statement(compiler) is None


def test_worker_read_only_json_metadata_preserves_original_decoder(postgres, monkeypatch):
    class Decoder(json.JSONDecoder):
        def decode(self, raw):
            raise AssertionError("SQL generation must never decode.")

    field = Document._meta.get_field("other")
    monkeypatch.setattr(field, "decoder", Decoder)
    monkeypatch.setattr(field, "encoder", json.JSONEncoder)
    for qs in (
        Document.objects.filter(other__ord__isnull=False).order_by("other__ord"),
        Document.objects.filter(other__isnull=False)
        .values("other__k")
        .annotate(n=models.Count("id"))
        .order_by("other__k"),
        Document.objects.values("other"),
    ):
        query = qs.query
        for _ in range(2):
            compiler = query.get_compiler(connection=postgres)
            assert _orm_resolved.compile_statement(compiler) is None
            expected = query.clone().get_compiler(connection=postgres).as_sql()
            assert _orm_resolved.compile_statement(compiler, extensions=True) == expected
            assert any(expr.output_field is field for expr, _, _ in compiler.select)
            assert field.decoder is Decoder

    # Selecting the same column must not make an encoder eligible to bind.
    for qs in (
        Document.objects.values("other").filter(other={"k": 1}),
        Document.objects.values("other__k").filter(other__k="x"),
    ):
        assert _orm_resolved.compile_statement(qs.query.get_compiler(connection=postgres), extensions=True) is None


def test_worker_metadata_cannot_bypass_registered_key_transforms(postgres, monkeypatch):
    class Custom(models.Transform):
        lookup_name = "latest"

        def __init__(self, *args, **kwargs):
            raise AssertionError("Application transform constructed during eligibility.")

    field = Document._meta.get_field("other")
    monkeypatch.setattr(field, "decoder", json.JSONDecoder)
    query = Document.objects.values("other").order_by("other__obj__latest").query
    monkeypatch.setitem(KeyTransform.class_lookups, "latest", Custom)
    assert _orm_resolved.compile_statement(query.get_compiler(connection=postgres), extensions=True) is None


@pytest.mark.parametrize(
    "expression",
    [
        F("data"),
        Value({"k": [2]}, output_field=models.JSONField()),
        models.ExpressionWrapper(F("data"), output_field=models.JSONField()),
        models.functions.Cast(F("data"), models.JSONField()),
        models.Case(models.When(label="x", then=F("data")), default=F("other"), output_field=models.JSONField()),
    ],
)
def test_order_by_existing_json_output(postgres, expression):
    query = Document.objects.annotate(payload=expression).order_by("-payload__k__0").query
    differential(query, postgres)


def test_ordered_annotation_never_binds_a_replacement_descriptor(postgres, monkeypatch):
    def unexpected(*args):
        raise AssertionError("A replacement field property ran.")

    query = Document.objects.annotate(payload=F("data")).order_by("payload__k").query
    monkeypatch.setattr(models.expressions.Col, "output_field", property(unexpected))
    assert _orm_resolved.compile_statement(query.get_compiler(connection=postgres)) is None
