"""DjangoJSONEncoder fields must keep PostgreSQL's deferred jsonb adaptation."""

from __future__ import annotations

import datetime as dt
import json
from decimal import Decimal
from functools import partial
from uuid import UUID

import pytest
from django.core.serializers import json as serializers
from django.core.serializers.json import DjangoJSONEncoder
from django.db import models
from django.db.backends.postgresql import operations
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models.sql import InsertQuery, UpdateQuery
from django.utils import duration
from django.utils.functional import lazy

from django_bolt import _orm_native, _orm_resolved
from django_bolt._orm_eligibility import can_bind, can_compile_query


class Document(models.Model):
    data = models.JSONField(encoder=DjangoJSONEncoder)

    class Meta:
        app_label = "django_json_encoder"


@pytest.fixture
def postgres(monkeypatch):
    monkeypatch.setattr(_orm_native, "enabled", True)
    return DatabaseWrapper({"OPTIONS": {}})


_START = dt.date(2024, 1, 1)
_DATA = {
    "start": _START,
    "revision": [
        dt.datetime(2024, 3, 1, 12, 10, 54, 123456, dt.UTC),
        {"amount": Decimal("20.90"), "key": UUID(int=1), "at": dt.time(11, 54, 1, 234567)},
        dt.timedelta(days=-1, seconds=3),
    ],
}


def _params(value, postgres):
    if type(value) in (tuple, list):
        return type(value)(_params(v, postgres) for v in value)
    if type(value) is postgres.Database.types.json.Jsonb:
        assert value.dumps(value.obj) == json.dumps(value.obj, cls=DjangoJSONEncoder)
        return type(value), value.obj, value.dumps
    return type(value), value


def _compare(query, postgres, *, worker=False):
    actual = _orm_resolved.compile_statement(query.clone().get_compiler(connection=postgres), extensions=worker)
    expected = query.clone().get_compiler(connection=postgres).as_sql()
    assert actual is not None
    assert _params(actual, postgres) == _params(expected, postgres)
    for _, params in actual if type(query) is InsertQuery else (actual,):
        assert can_bind(params, postgres.Database)
    assert postgres.connection is None


@pytest.mark.parametrize(
    "qs",
    [
        Document.objects.all(),
        Document.objects.values_list("data", "data__start"),
        Document.objects.filter(data__contains={"start": _START}),
        Document.objects.filter(data__start="2024-01-01"),
        Document.objects.filter(data__revision__1__amount=Decimal("20.90")),
        Document.objects.filter(data__start__in=[_START, "2024-02-01"]),
        Document.objects.filter(data=_DATA),
        Document.objects.order_by("-data__revision__1__key"),
        Document.objects.values("data__start").annotate(n=models.Count("pk")).order_by("n"),
        Document.objects.annotate(
            candidate=models.Value(_DATA, output_field=models.JSONField(encoder=DjangoJSONEncoder))
        )
        .values("candidate")
        .order_by("candidate__start"),
    ],
)
def test_encoded_queries_match_django(postgres, qs):
    assert can_compile_query(qs.query, sql_only=True)
    _compare(qs.query, postgres)


def test_encoded_update_and_bulk_insert_keep_adapters(postgres):
    update = Document.objects.filter(data__start=_START).query.chain(UpdateQuery)
    update.add_update_values({"data": _DATA})
    _compare(update, postgres)
    insert = InsertQuery(Document)
    insert.insert_values([Document._meta.get_field("data")], [Document(data=_DATA), Document(data={"day": _START})])
    _compare(insert, postgres, worker=True)


def _unexpected(*args, **kwargs):
    raise AssertionError("Eligibility must never execute application code.")


@pytest.mark.parametrize(
    ("owner", "name"),
    [
        (DjangoJSONEncoder, "default"),
        (DjangoJSONEncoder, "__init__"),
        (DjangoJSONEncoder, "encode"),
        (DjangoJSONEncoder, "ensure_ascii"),
        (json.JSONEncoder, "iterencode"),
        (json.encoder, "c_make_encoder"),
        (UUID, "__str__"),
        (duration, "_get_duration_components"),
        (operations.Jsonb, "__init__"),
        (operations.Jsonb, "dumps"),
        (json, "dumps"),
        (serializers, "is_aware"),
        (serializers, "duration_iso_string"),
        (operations, "get_json_dumps"),
    ],
)
def test_encoder_hooks_rechecked_before_compilation_and_binding(postgres, monkeypatch, owner, name):
    query = Document.objects.filter(data=_DATA).query
    compiler = query.get_compiler(connection=postgres)
    _, params = _orm_resolved.compile_statement(compiler)
    assert can_bind(params, postgres.Database)
    with monkeypatch.context() as patch:
        patch.setattr(
            owner,
            name,
            property(_unexpected) if name in ("ensure_ascii", "dumps") and owner is not json else _unexpected,
            raising=False,
        )
        assert _orm_resolved.compile_statement(compiler) is None
        assert not can_bind(params, postgres.Database)
    assert can_bind(params, postgres.Database)


def test_no_subclass_or_application_decoder(postgres, monkeypatch):
    class Encoder(DjangoJSONEncoder):
        default = _unexpected

    field = Document._meta.get_field("data")
    compiler = Document.objects.filter(data__start=_START).query.get_compiler(connection=postgres)
    for name, custom in (("encoder", Encoder), ("decoder", json.JSONDecoder)):
        with monkeypatch.context() as patch:
            patch.setattr(field, name, custom)
            assert _orm_resolved.compile_statement(compiler) is None
    value = postgres.ops.adapt_json_value(_DATA, Encoder)
    assert not can_bind((value,), postgres.Database)


def test_partial_state_and_nested_objects_rechecked_before_binding(postgres, monkeypatch):
    class Date(dt.date):
        isoformat = _unexpected

    class UserZone(dt.tzinfo):
        utcoffset = _unexpected

    value = postgres.ops.adapt_json_value(_DATA, DjangoJSONEncoder)
    assert can_bind(([value],), postgres.Database)
    with monkeypatch.context() as patch:
        patch.setitem(value.dumps.keywords, "default", _unexpected)
        assert not can_bind(([value],), postgres.Database)
    assert can_bind(([value],), postgres.Database)
    for dumps in (
        partial(json.dumps, cls=_unexpected),
        partial(json.dumps, 42, cls=DjangoJSONEncoder),
        partial(_unexpected, cls=DjangoJSONEncoder),
    ):
        value.dumps = dumps
        assert not can_bind((value,), postgres.Database)
    for item in (Date(2024, 1, 2), dt.datetime(2024, 1, 1, tzinfo=UserZone()), lazy(_unexpected, str)()):
        value = postgres.ops.adapt_json_value({"k": [item]}, DjangoJSONEncoder)
        assert not can_bind((value,), postgres.Database)
        query = Document.objects.filter(data={"k": [item]}).query
        assert _orm_resolved.compile_statement(query.get_compiler(connection=postgres)) is None


def test_aware_time_error_is_deferred_to_binding(postgres):
    query = Document.objects.filter(data={"time": dt.time(8, 15, tzinfo=dt.UTC)}).query
    _, expected = query.clone().get_compiler(connection=postgres).as_sql()
    _, actual = _orm_resolved.compile_statement(query.clone().get_compiler(connection=postgres))
    assert can_bind(actual, postgres.Database)
    with pytest.raises(ValueError) as stock:
        expected[0].dumps(expected[0].obj)
    with pytest.raises(ValueError) as native:
        actual[0].dumps(actual[0].obj)
    assert str(native.value) == str(stock.value)
