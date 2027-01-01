"""Application key adapters belong to the worker holding Django's compiler."""

from __future__ import annotations

from uuid import UUID

import pytest
from django.db import models
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models import F
from django.db.models.lookups import Exact

from django_bolt import _orm_native, _orm_resolved
from django_bolt._orm_eligibility import can_compile, can_compile_query


class Key:
    def __init__(self, value):
        self.value = value


class EncodedKey(models.CharField):
    def __init__(self, **kwargs):
        super().__init__(max_length=24, **kwargs)

    def to_python(self, value):
        return value if type(value) is Key else Key(value)

    def get_db_prep_value(self, value, connection, prepared=False):
        self.calls.append((value, connection, prepared))
        if value.value == "bad":
            raise ValueError("missing external key")
        return f"key:{value.value}"


class Bucket(models.Model):
    code = EncodedKey(primary_key=True)

    class Meta:
        app_label = "resolved_keys"


class Row(models.Model):
    bucket = models.ForeignKey(Bucket, on_delete=models.CASCADE)

    class Meta:
        app_label = "resolved_keys"


@pytest.fixture
def postgres(monkeypatch):
    monkeypatch.setattr(_orm_native, "enabled", True)
    monkeypatch.setattr(Bucket._meta.pk, "calls", [], raising=False)
    return DatabaseWrapper({"OPTIONS": {}})


@pytest.mark.parametrize(("model", "key"), [(Bucket, "pk"), (Row, "bucket")])
def test_custom_primary_key_and_relation_prepare_once_on_worker(postgres, model, key):
    obj = Key("one")
    query = model.objects.filter(**{key: obj})[:21].query
    original = query.where.children[0]
    before = query.alias_refcount.copy()
    compiler = query.clone().get_compiler(connection=postgres)
    assert not can_compile(compiler)
    assert not can_compile_query(query)
    assert _orm_resolved.compile_statement(compiler) is None
    assert not Bucket._meta.pk.calls
    actual = _orm_resolved.compile_statement(compiler, extensions=True)
    assert Bucket._meta.pk.calls == [(obj, postgres, True)]
    assert actual == query.clone().get_compiler(connection=postgres).as_sql()
    assert actual[1] == ("key:one",)
    assert query.alias_refcount == before
    assert query.where.children[0] is original
    assert original.rhs is obj
    assert postgres.connection is None


def test_key_in_preserves_uuid_field_conversion(postgres):
    calls = []

    class Normalized(models.UUIDField):
        def get_prep_value(self, value):
            return str(value)

        def get_db_prep_value(self, value, connection, prepared=False):
            calls.append((value, prepared))
            return super().get_db_prep_value(value, connection, prepared=False)

    class Order(models.Model):
        token = Normalized(primary_key=True)

        class Meta:
            app_label = "resolved_keys"

    ids = [UUID(int=3), UUID(int=7)]
    query = Order.objects.filter(pk__in=[*ids, ids[0]]).query
    compiler = query.clone().get_compiler(connection=postgres)
    assert _orm_resolved.compile_statement(compiler) is None
    assert not calls
    actual = _orm_resolved.compile_statement(compiler, extensions=True)
    assert calls == [(str(value), True) for value in ids]
    assert actual == query.clone().get_compiler(connection=postgres).as_sql()
    assert actual[1] == tuple(ids)


def test_custom_key_adapter_exception_is_not_retried(postgres):
    bad = Key("bad")
    compiler = Bucket.objects.filter(pk=bad).query.get_compiler(connection=postgres)
    with pytest.raises(ValueError, match="missing external key"):
        _orm_resolved.compile_statement(compiler, extensions=True)
    assert Bucket._meta.pk.calls == [(bad, postgres, True)]


@pytest.mark.parametrize("change", ["instance", "resolver", "sql", "expression", "nested"])
def test_custom_key_validation_declines_without_preparation(postgres, monkeypatch, change):
    def forbidden(*args):
        raise AssertionError("Application hook executed during preflight.")

    qs = Bucket.objects.filter(pk=Key("one"))
    if change == "instance":
        monkeypatch.setattr(Bucket._meta.pk, "get_db_prep_value", forbidden)
    elif change == "resolver":
        monkeypatch.setattr(Exact, "get_db_prep_lookup", forbidden)
    elif change == "sql":
        monkeypatch.setattr(EncodedKey, "select_format", forbidden)
    elif change == "expression":
        qs = Bucket.objects.filter(pk=F("code"))
    else:
        qs = Row.objects.filter(bucket__in=qs)
    compiler = qs.query.get_compiler(connection=postgres)
    assert _orm_resolved.compile_statement(compiler, extensions=True) is None
    assert not Bucket._meta.pk.calls


@pytest.mark.asyncio
async def test_custom_primary_key_is_bound_only_outside_an_event_loop(postgres):
    compiler = Bucket.objects.filter(pk=Key("one")).query.get_compiler(connection=postgres)
    assert not can_compile(compiler, worker_keys=True)
    assert _orm_resolved.compile_statement(compiler, extensions=True) is None
    assert not Bucket._meta.pk.calls


def test_preflight_retains_stock_predicates_around_custom_keys(postgres):
    left, right = Key("left"), Key("right")
    query = Row.objects.filter(models.Q(pk=12, bucket=left) | models.Q(pk__gt=1, bucket=right)).query
    compiler = query.clone().get_compiler(connection=postgres)
    actual = _orm_resolved.compile_statement(compiler, extensions=True)
    assert Bucket._meta.pk.calls == [(left, postgres, True), (right, postgres, True)]
    assert actual == query.clone().get_compiler(connection=postgres).as_sql()


def test_preflight_decline_avoids_application_key_adapter(postgres, monkeypatch):
    query = Row.objects.filter(bucket=Key("left"), pk__gt=1).query
    second = query.where.children[1]
    monkeypatch.setattr(second, "lookup_name", "broken")
    compiler = query.get_compiler(connection=postgres)
    assert _orm_resolved.compile_statement(compiler, extensions=True) is None
    assert not Bucket._meta.pk.calls


@pytest.mark.parametrize("name", ["lookup_name", "get_db_prep_lookup", "unexpected"])
def test_custom_key_siblings_are_checked_before_binding(postgres, name):
    query = Row.objects.filter(models.Q(bucket=Key("first")) | models.Q(bucket=Key("second"))).query
    setattr(query.where.children[0].children[1], name, "replaced")
    assert _orm_resolved.compile_statement(query.get_compiler(connection=postgres), extensions=True) is None
    assert not Bucket._meta.pk.calls
