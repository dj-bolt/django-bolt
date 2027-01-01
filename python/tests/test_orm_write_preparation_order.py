"""Compare failed write side effects and the first error with stock Django."""

from __future__ import annotations

import pytest
from django.db import models
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models.functions import Cast
from django.db.models.sql import InsertQuery, UpdateQuery

from django_bolt import _orm_native, _orm_native_writes, _orm_postgres, _orm_writes
from django_bolt._orm_resolved import compile_statement, render


class Record(models.Model):
    started = models.DateTimeField(auto_now_add=True)
    first = models.IntegerField()
    second = models.IntegerField()
    third = models.IntegerField()
    finished = models.DateTimeField(auto_now_add=True)

    class Meta:
        app_label = "write_order"


@pytest.fixture
def postgres(monkeypatch):
    monkeypatch.setattr(_orm_native, "enabled", True)
    return DatabaseWrapper({"OPTIONS": {}})


def bad_value(name):
    return models.Value(name, output_field=models.IntegerField())


def failed_write(postgres, native, rows, *, update=False):
    if update:
        query = Record.objects.filter(pk=1).query.chain(UpdateQuery)
        query.add_update_values(rows[0])
        query.clear_select_clause()
        objects = []
    else:
        query = InsertQuery(Record)
        objects = [Record(**values) for values in rows]
        query.insert_values([f for f in Record._meta.local_fields if not f.primary_key], objects)
    compiler = query.get_compiler(connection=postgres)
    with pytest.raises((ValueError, AttributeError)) as caught:
        compile_statement(compiler) if native else compiler.as_sql()
    assert postgres.connection is None
    stamps = [(obj.started is not None, obj.finished is not None) for obj in objects]
    return type(caught.value), caught.value.args, stamps


@pytest.mark.parametrize("update", [False, True], ids=["insert", "update"])
@pytest.mark.parametrize("bad_literal", ["first", "third", None])
@pytest.mark.parametrize("expression", ["value", "cast", "case"])
def test_write_preserves_preparation_and_expression_error_order(postgres, update, bad_literal, expression):
    def run(native):
        value = bad_value("invalid expression")
        if expression == "cast":
            value = Cast(value, models.IntegerField())
        elif expression == "case":
            value = models.Case(models.When(pk=1, then=value), default=2)
        row = {"first": 1, "second": value, "third": 3}
        if bad_literal:
            row[bad_literal] = "invalid literal"
        return failed_write(postgres, native, [row], update=update)

    assert run(True) == run(False)


@pytest.mark.parametrize("later_literal", [False, True])
def test_bulk_insert_finishes_preparation_then_renders_in_row_order(postgres, later_literal):
    def run(native):
        rows = [
            {"first": 1, "second": bad_value("first row"), "third": 3},
            {"first": bad_value("second row"), "second": 2, "third": "bad" if later_literal else 3},
        ]
        return failed_write(postgres, native, rows)

    assert run(True) == run(False)


@pytest.mark.parametrize("method", ["adapt_integerfield_value", "bulk_insert_sql"])
def test_temporary_backend_overrides_at_first_use_and_after_warmup(postgres, monkeypatch, method):
    monkeypatch.setattr(_orm_postgres, "_validated_backend", None)
    monkeypatch.setattr(_orm_native_writes, "_validated_operations", None)

    def compiler():
        query = InsertQuery(Record)
        query.insert_values([Record._meta.get_field("first")], [Record(first=1), Record(first=2)])
        return query.get_compiler(connection=postgres)

    calls = []

    def reject(*args, **kwargs):
        calls.append(method)
        raise RuntimeError("Rejected by the backend")

    for attempt in (1, 2):
        with monkeypatch.context() as patch:
            patch.setattr(type(postgres.ops), method, reject)
            assert not _orm_writes._safe_backend(postgres)
            with pytest.raises(RuntimeError, match="Rejected by the backend"):
                render(compiler())
            assert calls == [method] * attempt
        assert _orm_writes._safe_backend(postgres)
        assert compile_statement(compiler()) == compiler().as_sql()
