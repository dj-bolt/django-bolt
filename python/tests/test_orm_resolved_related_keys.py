"""Multi-column ForeignObject lookups must read the right loaded model attributes."""

from __future__ import annotations

import pytest
from django.db import models
from django.db.models.fields.composite import CompositeAttribute
from django.db.models.fields.related_lookups import RelatedExact
from django.test.utils import isolate_apps

from django_bolt._orm_eligibility import can_compile_query
from django_bolt._orm_resolved import compile_statement

from . import test_orm_resolved_functions as functions

postgres = functions.postgres


@pytest.fixture
def accounts():
    with isolate_apps("tests"):

        class Account(models.Model):
            region = models.CharField(max_length=8)
            code = models.IntegerField()

            class Meta:
                app_label = "tests"
                unique_together = (("code", "region"),)

        class Entry(models.Model):
            owner_code = models.IntegerField()
            owner_region = models.CharField(max_length=8)
            owner = models.ForeignObject(
                Account,
                from_fields=("owner_code", "owner_region"),
                to_fields=("code", "region"),
                on_delete=models.CASCADE,
            )

            class Meta:
                app_label = "tests"

        yield Account, Entry


@pytest.fixture
def composite_accounts():
    with isolate_apps("tests"):

        class Tenant(models.Model):
            class Meta:
                app_label = "tests"

        class AbstractAccount(models.Model):
            pk = models.CompositePrimaryKey("tenant_id", "number")
            tenant = models.ForeignKey(Tenant, models.CASCADE)
            number = models.SmallIntegerField()

            class Meta:
                app_label = "tests"
                abstract = True

        class Account(AbstractAccount):
            class Meta:
                app_label = "tests"

        class Entry(models.Model):
            pk = models.CompositePrimaryKey("tenant", "number")
            tenant = models.ForeignKey(Tenant, models.CASCADE)
            number = models.SmallIntegerField()
            account_number = models.SmallIntegerField()
            owner = models.ForeignObject(
                Account,
                from_fields=("account_number", "tenant_id"),
                to_fields=("number", "tenant_id"),
                on_delete=models.CASCADE,
                related_name="entries",
            )

            class Meta:
                app_label = "tests"

        yield Account, Entry


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("lookup", ["exact", "lt", "lte", "gt", "gte", "in"])
def test_loaded_composite_key_order(postgres, composite_accounts, reverse, lookup):
    Account, Entry = composite_accounts
    source, target, name = (Account, Entry, "entries") if reverse else (Entry, Account, "owner")

    def compiler():
        key = target(tenant_id=13, number=7)
        rhs = [key, target(tenant_id=14, number=2)] if lookup == "in" else key
        query = source.objects.filter(**{f"{name}__{lookup}": rhs}).order_by("pk").query
        return query.get_compiler(connection=postgres)

    # Stock Django may normalize the RHS in place. Start with independent
    # model instances so neither compiler can reuse the other's result.
    actual = compile_statement(compiler())
    expected = compiler().as_sql()
    assert actual == expected
    assert actual[1][:2] == ((13, 7) if reverse else (7, 13))
    assert [type(v) for v in actual[1]] == [type(v) for v in expected[1]]
    assert postgres.connection is None


def test_loaded_key_with_cold_options_cache(postgres, composite_accounts, monkeypatch):
    Account, Entry = composite_accounts
    account = Account(tenant_id=13, number=7)
    query = Entry.objects.filter(owner=account).query
    monkeypatch.delitem(vars(Account._meta), "_forward_fields_map", raising=False)
    monkeypatch.delitem(vars(Account._meta.pk), "fields", raising=False)
    assert can_compile_query(query, sql_only=True)
    assert "_forward_fields_map" not in vars(Account._meta)
    assert "fields" not in vars(Account._meta.pk)
    assert compile_statement(query.get_compiler(connection=postgres))[1] == (7, 13)


@pytest.mark.parametrize("hook", ["missing", "null", "component", "composite", "inherited"])
def test_unsafe_composite_key_access_declines(postgres, composite_accounts, monkeypatch, hook):
    Account, Entry = composite_accounts
    account = Account(tenant_id=13, number=7)
    query = Entry.objects.filter(owner=account).query

    def unexpected(*args):
        raise AssertionError("Unexpected access to a model instance")

    assert can_compile_query(query, sql_only=True)
    if hook == "missing":
        del account.__dict__["tenant_id"]
    elif hook == "null":
        account.number = None
    elif hook == "component":
        monkeypatch.setattr(Account, "number", property(unexpected))
    elif hook == "composite":
        monkeypatch.setattr(CompositeAttribute, "__get__", unexpected)
    else:
        monkeypatch.setattr(Account.__base__, "_is_pk_set", unexpected)
    assert compile_statement(query.get_compiler(connection=postgres)) is None
    assert postgres.connection is None


@pytest.mark.parametrize("lookup", ["exact", "lt", "lte", "gt", "gte", "in"])
def test_relation_target_order_and_repeated_compilation(postgres, accounts, lookup):
    Account, Entry = accounts

    def query():
        account = Account(id=42, code=7, region="BE")
        rhs = [account, Account(id=43, code=5, region="ES")] if lookup == "in" else account
        return account, Entry.objects.filter(**{f"owner__{lookup}": rhs}).query

    original, expected = query()
    candidate, actual = query()
    for code in (7, 9):
        original.code = candidate.code = code
        sql = expected.get_compiler(connection=postgres).as_sql()
        assert compile_statement(actual.get_compiler(connection=postgres)) == sql
        assert sql[1][:2] == (code if lookup == "in" else 7, "BE")
    assert postgres.connection is None


@pytest.mark.parametrize("lookup", ["exact", "gt", "in"])
def test_invalid_related_key_width_uses_django_error(postgres, accounts, lookup):
    _, Entry = accounts

    def compiler():
        rhs = [(42,)] if lookup == "in" else (42,)
        return Entry.objects.filter(**{f"owner__{lookup}": rhs}).query.get_compiler(connection=postgres)

    with pytest.raises(ValueError) as expected:
        compiler().as_sql()
    with pytest.raises(ValueError) as actual:
        compile_statement(compiler())
    assert actual.value.args == expected.value.args


def test_related_subquery_requires_in(postgres, accounts):
    Account, Entry = accounts

    def compiler():
        rhs = Account.objects.values("code", "region")[:1]
        return Entry.objects.filter(owner=rhs).query.get_compiler(connection=postgres)

    with pytest.raises(ValueError) as expected:
        compiler().as_sql()
    with pytest.raises(ValueError) as actual:
        compile_statement(compiler())
    assert actual.value.args == expected.value.args


@pytest.mark.parametrize("hook", ["deferred", "descriptor", "primary_key", "setter"])
def test_declines_custom_or_unloaded_related_keys(postgres, accounts, monkeypatch, hook):
    Account, Entry = accounts
    account = Account(id=42, code=7, region="BE")
    query = Entry.objects.filter(owner=account).query
    assert can_compile_query(query, sql_only=True)

    def unexpected(*args):
        raise AssertionError("Application hooks must stay on Django's original thread")

    if hook == "deferred":
        del account.region
    elif hook == "descriptor":
        monkeypatch.setattr(Account, "code", property(unexpected))
    elif hook == "primary_key":
        monkeypatch.setattr(Account, "_get_pk_val", unexpected)
    else:
        monkeypatch.setattr(RelatedExact, "__setattr__", unexpected)
    assert compile_statement(query.get_compiler(connection=postgres)) is None
    assert postgres.connection is None
