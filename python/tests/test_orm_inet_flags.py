"""Preserve inet adapters and integer flag values through native SQL preparation."""

from __future__ import annotations

import ipaddress
from enum import Flag, IntFlag

import pytest
from django.db import models
from django.db.backends.postgresql import operations
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models.sql import InsertQuery, UpdateQuery
from psycopg.adapt import AdaptersMap
from psycopg.types.net import InterfaceDumper

from django_bolt import _orm_ip, _orm_native, _orm_resolved
from django_bolt._orm_eligibility import can_bind, safe_value


class Permission(IntFlag):
    READ = 1
    WRITE = 2


class Endpoint(models.Model):
    address = models.GenericIPAddressField(unpack_ipv4=True)
    permissions = models.IntegerField()

    class Meta:
        app_label = "orm_inet_flags"


@pytest.fixture
def postgres(monkeypatch):
    monkeypatch.setattr(_orm_native, "enabled", True)
    return DatabaseWrapper({"OPTIONS": {}})


def _compare(query, postgres):
    expected = query.clone().get_compiler(connection=postgres).as_sql()
    actual = _orm_resolved.compile_statement(query.clone().get_compiler(connection=postgres))
    assert actual == expected
    pairs = zip(actual, expected, strict=True) if type(query) is InsertQuery else [(actual, expected)]
    for (_, params), (_, reference) in pairs:
        assert [type(item) for item in params] == [type(item) for item in reference]
        assert can_bind(params, postgres.Database)
    assert postgres.connection is None
    return actual


@pytest.mark.parametrize("address", ["127.0.0.1", "2001:db8::1"])
@pytest.mark.parametrize("lookup", ["contains", "icontains", "startswith", "istartswith", "endswith", "iendswith"])
def test_address_patterns_prepare_text(postgres, address, lookup):
    literal = ipaddress.ip_address(address)
    qs = Endpoint.objects.filter(**{f"address__{lookup}": literal})
    sql, params = _compare(qs.query, postgres)
    assert "HOST(" in sql and "LIKE" in sql
    assert type(params[0]) is str and address in params[0]


def test_inet_addresses_keep_psycopg_types_in_lookup_and_unnest(postgres):
    values = ["::ffff:127.0.0.1", "2001:0db8:0::1"]
    query = Endpoint.objects.filter(address__in=values).query
    _, params = _compare(query, postgres)
    assert [type(item) for item in params] == [ipaddress.IPv4Address, ipaddress.IPv6Address]
    insert = InsertQuery(Endpoint)
    insert.insert_values(
        [Endpoint._meta.get_field("address"), Endpoint._meta.get_field("permissions")],
        [Endpoint(address=address, permissions=Permission.READ) for address in values],
    )
    [(sql, columns)] = _compare(insert, postgres)
    assert "UNNEST" in sql
    assert list(columns[0]) == list(params)


@pytest.mark.parametrize("value", [Permission.READ, Permission.READ | Permission.WRITE, Permission(0), Permission(8)])
def test_typed_integer_flags_in_expressions_and_writes(postgres, value):
    field = Endpoint._meta.get_field("permissions")
    expr = models.Value(value, output_field=field)
    qs = Endpoint.objects.annotate(candidate=expr).filter(permissions=expr)
    _, params = _compare(qs.query, postgres)
    assert tuple(params) == (int(value), int(value))
    update = Endpoint.objects.all().query.chain(UpdateQuery)
    update.add_update_values({"permissions": models.Case(models.When(pk=1, then=expr), default=0)})
    _compare(update, postgres)
    insert = InsertQuery(Endpoint)
    insert.insert_values([field], [Endpoint(permissions=expr)])
    _compare(insert, postgres)
    assert can_bind([value], postgres.Database)


def test_combined_flags_keep_working_after_bitwise_inversion(postgres, monkeypatch):
    full = Permission.READ | Permission.WRITE
    assert ~full == 0
    assert safe_value(full)
    assert can_bind([full], postgres.Database)
    _compare(Endpoint.objects.filter(permissions=models.Value(full)).query, postgres)
    monkeypatch.setitem(vars(full), "_inverted_", object())
    assert not safe_value(full)


def _unexpected(*args, **kwargs):
    raise AssertionError("preflight invoked a custom method")


@pytest.mark.parametrize("method", ["__str__", "__or__", "__int__", "resolve_expression", "as_sql"])
def test_flags_recheck_class_and_member_overrides(postgres, monkeypatch, method):
    value = Permission.READ | Permission.WRITE
    assert safe_value(value)
    with monkeypatch.context() as patch:
        patch.setattr(Permission, method, _unexpected, raising=False)
        assert not safe_value(value)
        assert not can_bind([value], postgres.Database)
    with monkeypatch.context() as patch:
        patch.setattr(Flag, "resolve_expression", _unexpected, raising=False)
        assert not safe_value(value)
    monkeypatch.setattr(value, "as_sql", _unexpected, raising=False)
    assert not safe_value(value)


@pytest.mark.parametrize(
    ("owner", "method"),
    [
        (ipaddress.IPv4Address, "__str__"),
        (ipaddress.IPv4Address, "packed"),
        (ipaddress.IPv6Address, "ipv4_mapped"),
        (ipaddress.IPv6Address, "version"),
        (ipaddress, "v6_int_to_packed"),
        (operations, "Inet"),
    ],
)
def test_address_hooks_checked_before_sql_and_before_driver_binding(postgres, monkeypatch, owner, method):
    addresses = [ipaddress.ip_address("127.0.0.1"), ipaddress.ip_address("2001:db8::1")]
    query = Endpoint.objects.filter(address__icontains=addresses[0]).query
    compiler = query.get_compiler(connection=postgres)
    for cold in (False, True):
        assert can_bind([addresses], postgres.Database)
        with monkeypatch.context() as patch:
            patch.setattr(owner, method, _unexpected if method.startswith(("__", "v6_")) else property(_unexpected))
            if cold:
                _orm_ip._guard.cache_clear()
            assert not can_bind([addresses], postgres.Database)
            assert _orm_resolved.compile_statement(compiler) is None
    assert can_bind([addresses], postgres.Database)


def test_custom_address_values_and_dumpers_are_rejected_without_callbacks(postgres, monkeypatch):
    class CustomAddress(ipaddress.IPv4Address):
        __str__ = _unexpected

    class CustomDumper(InterfaceDumper):
        dump = _unexpected

    literal = ipaddress.ip_address("127.0.0.1")
    assert not safe_value(CustomAddress("127.0.0.1"))
    assert not can_bind([literal], object())
    for method in ("quote", "dump", "upgrade"):
        with monkeypatch.context() as patch:
            patch.setattr(InterfaceDumper, method, _unexpected)
            assert not can_bind([literal], postgres.Database)
    assert can_bind([literal], postgres.Database)
    registry = AdaptersMap(postgres.Database.adapters)
    registry.register_dumper(ipaddress.IPv4Address, CustomDumper)
    monkeypatch.setattr(postgres.Database, "adapters", registry)
    assert not can_bind([literal], postgres.Database)


def test_overridden_slot_contents_are_rejected_without_conversion(postgres):
    class Int(int):
        to_bytes = _unexpected

    ipv4 = ipaddress.ip_address("127.0.0.1")
    ipv4._ip = Int(1)
    ipv6 = ipaddress.ip_address("::1")
    ipv6._scope_id = object()
    for value in (ipv4, ipv6):
        assert not safe_value(value)
        assert not can_bind([value], postgres.Database)


@pytest.mark.parametrize("on_instance", [False, True])
def test_adapt_ipaddress_override_keeps_exact_lookup_on_owner(postgres, monkeypatch, on_instance):
    query = Endpoint.objects.filter(address="127.0.0.1").query
    _compare(query, postgres)
    owner = postgres.ops if on_instance else type(postgres.ops)
    with monkeypatch.context() as patch:
        patch.setattr(owner, "adapt_ipaddressfield_value", _unexpected)
        assert _orm_resolved.compile_statement(query.get_compiler(connection=postgres)) is None
    _compare(query, postgres)
