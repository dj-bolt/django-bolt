"""The expression tree and the worker's field preparation have separate lifetimes."""

from __future__ import annotations

from datetime import date

import pytest
from django.core.serializers.json import DjangoJSONEncoder
from django.db import models
from django.db.models import F, Value
from django.db.models.functions import Lower
from django.db.models.sql import InsertQuery, UpdateQuery
from django.test.utils import isolate_apps
from django.utils.functional import lazy

from django_bolt._orm_resolved import compile_statement
from tests import test_orm_write_extensions as writes

postgres = writes.postgres


@pytest.mark.parametrize("operation", ["insert", "bulk", "update", "case"])
@pytest.mark.parametrize("fail", [False, True])
@isolate_apps()
def test_lazy_parameters_are_prepared_exactly_once_in_order(postgres, operation, fail):
    calls = []

    def load(text):
        calls.append(("text", text))
        if fail:
            raise ValueError("cannot convert text")
        return text.lower()

    class Score(models.IntegerField):
        def pre_save(self, obj, add):
            calls.append(("save", obj.score))
            return obj.score

        def get_prep_value(self, value):
            calls.append(("prepare", value))
            return super().get_prep_value(value)

    class Asset(models.Model):
        score = Score()
        label = models.CharField(max_length=32)
        path = models.FileField(blank=True)

        class Meta:
            app_label = "worker_write"

    def query():
        def label(text):
            return Value(lazy(load, str)(text), output_field=Asset._meta.get_field("label"))

        if operation in ("update", "case"):
            q = Asset.objects.filter(pk=1).query.chain(UpdateQuery)
            text = label("ABC")
            if operation == "case":
                text = models.Case(models.When(pk=1, then=text), default=F("label"))
            q.add_update_values({"score": 3, "label": text})
        else:
            q = InsertQuery(Asset)
            rows = [Asset(score=3, label=Lower(label("ABC")), path="upload/a")]
            if operation == "bulk":
                rows.append(Asset(score=7, label=Lower(label("DEF")), path="upload/b"))
            q.insert_values([Asset._meta.get_field(n) for n in ("score", "label", "path")], rows)
        return q.get_compiler(connection=postgres)

    stock = query()
    if fail:
        with pytest.raises(ValueError, match="cannot convert text"):
            stock.as_sql()
    else:
        expected = stock.as_sql()
    expected_calls = calls.copy()
    assert expected_calls and expected_calls.count(("text", "ABC")) == 1
    calls.clear()
    compiler = query()
    assert compile_statement(compiler) is None
    assert not calls
    if fail:
        with pytest.raises(ValueError, match="cannot convert text"):
            compile_statement(compiler, extensions=True)
    else:
        assert compile_statement(compiler, extensions=True) == expected
    assert calls == expected_calls
    assert postgres.connection is None


@pytest.mark.parametrize("operation", ["insert", "update"])
@pytest.mark.parametrize("empty", [False, True])
@isolate_apps()
def test_encoded_json_value_preserves_driver_binding(postgres, operation, empty):
    class Asset(models.Model):
        payload = models.JSONField(encoder=DjangoJSONEncoder, null=True)
        path = models.FileField()

        class Meta:
            app_label = "worker_write"

    def compiler():
        field = Asset._meta.get_field("payload")
        value = None if empty else {"when": date(2026, 5, 6)}
        payload = Value(value, output_field=field)
        if operation == "insert":
            q = InsertQuery(Asset)
            q.insert_values([field, Asset._meta.get_field("path")], [Asset(payload=payload, path="file.txt")])
        else:
            q = Asset.objects.filter(pk=2).query.chain(UpdateQuery)
            q.add_update_values({"payload": payload, "path": "file.txt"})
        return q.get_compiler(connection=postgres)

    expected = compiler().as_sql()
    actual = compile_statement(compiler(), extensions=True)
    assert actual is not None
    assert repr(actual) == repr(expected)
    assert postgres.connection is None


@isolate_apps()
def test_earlier_field_can_replace_a_later_expression(postgres):
    calls = []

    class Counter(models.IntegerField):
        def pre_save(self, obj, add):
            calls.append(obj.count)
            obj.text = Lower(Value("CHANGED"))
            return obj.count

    class Entry(models.Model):
        count = Counter()
        text = models.TextField()

        class Meta:
            app_label = "worker_write"

    def compiler():
        q = InsertQuery(Entry)
        q.insert_values(
            [Entry._meta.get_field(n) for n in ("count", "text")],
            [Entry(count=1, text=Lower(Value("ORIGINAL")))],
        )
        return q.get_compiler(connection=postgres)

    expected = compiler().as_sql()
    calls.clear()
    assert compile_statement(compiler(), extensions=True) == expected
    assert calls == [1]
