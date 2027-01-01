"""Check PostgreSQL's identifier policy against the installed Django release."""

from __future__ import annotations

import pytest
from django.db import models
from django.db.backends.postgresql import compiler as pg
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models.sql import UpdateQuery
from django.db.models.sql.compiler import SQLCompiler
from django.test.utils import isolate_apps

from django_bolt import _orm_native
from django_bolt._orm_resolved import compile_statement, render


@pytest.fixture
def entries(monkeypatch):
    monkeypatch.setattr(_orm_native, "enabled", True)
    with isolate_apps("tests"):

        class Entry(models.Model):
            amount = models.IntegerField(db_column="total$")

            class Meta:
                app_label = "tests"

        # A self-join receives a generated T2 alias, hiding the supplied name.
        class Child(models.Model):
            parent = models.ForeignKey(Entry, models.CASCADE, related_name="children")

            class Meta:
                app_label = "tests"

        yield Entry.objects


def compare(query, renderer=compile_statement):
    connection = DatabaseWrapper({"OPTIONS": {}})
    stock = query.clone().get_compiler(connection=connection)
    candidate = query.clone().get_compiler(connection=connection)
    try:
        expected = stock.as_sql()
    except ValueError as error:
        with pytest.raises(ValueError) as raised:
            compile_statement(candidate)
        assert raised.value.args == error.args
    else:
        assert renderer(candidate) == expected
    assert connection.connection is None


def test_filtered_relation_alias_in_selected_column_and_join_only(entries):
    projected = entries.alias(**{"related$": models.FilteredRelation("children")}).values("related$")
    # Before PostgreSQL added its own guard, Django emitted this alias
    # unquoted. Leave that unsupported identifier with the original compiler.
    legacy = pg.SQLCompiler is SQLCompiler and hasattr(SQLCompiler, "quote_name_unless_alias")
    renderer = render if legacy else compile_statement
    compare(projected.query, renderer)
    compare(projected.values("pk").query, renderer)


def test_column_name_and_quoted_output_alias_use_their_own_rules(entries):
    compare(entries.values("amount").query)
    compare(entries.values(**{"projected$": models.F("pk")}).query)


def test_update_uses_select_identifier_policy_only_in_its_subquery(entries):
    query = entries.filter(amount=7).query.chain(UpdateQuery)
    query.add_update_values({"amount": models.F("amount") + 1})
    compare(query)
    query = entries.filter(pk__in=entries.values("amount")).query.chain(UpdateQuery)
    query.add_update_values({"amount": 7})
    compare(query)
