"""Quoted table and column names in PostgreSQL DML."""

from __future__ import annotations

import pytest
from django.db import models
from django.db.models.sql import DeleteQuery, InsertQuery, UpdateQuery

from django_bolt._orm_resolved import compile_statement

from . import test_orm_resolved_writes as writes

postgres = writes.postgres


class QuotedKey(models.Model):
    id = models.AutoField(primary_key=True, db_column='"quoted_id"')

    class Meta:
        app_label = "quoted_dml"


class QuotedTable(models.Model):
    class Meta:
        app_label = "quoted_dml"
        db_table = '"table with space"'


class Ledger(models.Model):
    amount = models.IntegerField(db_column='"gross ""total"""')

    class Meta:
        app_label = "quoted_dml"
        db_table = '"public"."balance.sheet"'


@pytest.mark.parametrize("model", [QuotedKey, QuotedTable, Ledger])
def test_prequoted_identifiers_use_the_same_sql_and_bound_values(postgres, model):
    insert = InsertQuery(model)
    fields = [field for field in model._meta.concrete_fields if not field.primary_key]
    insert.insert_values(fields, [model(**{field.name: 17 for field in fields})])
    expected = insert.clone().get_compiler(connection=postgres)
    actual = insert.clone().get_compiler(connection=postgres)
    actual.returning_fields = expected.returning_fields = [model._meta.pk]
    assert compile_statement(actual) == expected.as_sql()
    assert actual.returning_params == expected.returning_params

    qs = model.objects.filter(pk=42)
    writes.compare(qs.query, postgres)
    writes.compare(qs.query.chain(DeleteQuery), postgres)
    update = qs.query.chain(UpdateQuery)
    update.add_update_values({field.name: 23 for field in fields or [model._meta.pk]})
    writes.compare(update, postgres)


@pytest.mark.parametrize("name", ['"unfinished', 'end"', '"one", "two"', '"schema"."table"."extra"', '"%s"', '""'])
def test_non_identifiers_decline_before_insert(postgres, monkeypatch, name):
    monkeypatch.setattr(QuotedTable._meta, "db_table", name)
    insert = InsertQuery(QuotedTable)
    insert.insert_values([], [QuotedTable()])
    compiler = insert.get_compiler(connection=postgres)
    compiler.returning_fields = [QuotedTable._meta.pk]
    assert compile_statement(compiler) is None
    assert postgres.connection is None
