"""Worker write previews must leave live field and expression preparation to Django's order."""

from __future__ import annotations

import warnings
from datetime import date, datetime

import pytest
from django.db import models
from django.db.models import F, Value
from django.db.models.functions import ExtractYear, Greatest, Length, StrIndex
from django.db.models.sql import InsertQuery, UpdateQuery
from django.test.utils import isolate_apps, override_settings
from django.utils.functional import lazy

from django_bolt._orm_resolved import compile_statement
from tests import test_orm_write_extensions as writes

postgres = writes.postgres


@pytest.mark.parametrize("fail", [False, True])
@override_settings(USE_TZ=True, TIME_ZONE="UTC")
@isolate_apps()
def test_where_binding_warns_once_after_successful_assignments(postgres, fail):
    calls = []

    class Score(models.IntegerField):
        def get_db_prep_save(self, value, connection):
            calls.append(value)
            if fail:
                raise ValueError("invalid score")
            return super().get_db_prep_save(value, connection)

    class Entry(models.Model):
        score = Score()
        revision = models.IntegerField()
        stamp = models.DateTimeField()

        class Meta:
            app_label = "worker_write"

    def render(native):
        stamp = Value(datetime(2026, 2, 3, 12), output_field=models.DateTimeField())
        query = Entry.objects.filter(stamp=stamp).query.chain(UpdateQuery)
        query.add_update_values({"score": 10, "revision": F("revision") + 1})
        compiler = query.get_compiler(connection=postgres)

        def compile_query():
            return compile_statement(compiler, extensions=True) if native else compiler.as_sql()

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            if fail:
                with pytest.raises(ValueError, match="invalid score"):
                    compile_query()
                result = None
            else:
                result = compile_query()
        return result, [(event.category, str(event.message)) for event in caught]

    expected = render(False)
    assert len(expected[1]) == (0 if fail else 1)
    if not fail:
        assert expected[1][0][0] is RuntimeWarning and "naive datetime" in expected[1][0][1]
    assert calls == [10]
    calls.clear()
    assert render(True) == expected
    assert calls == [10]
    assert postgres.connection is None


@pytest.mark.parametrize("kind", ["year", "index", "array", "nested"])
@isolate_apps()
def test_generated_insert_expression_binds_each_operand_once(postgres, kind):
    calls = []

    def text():
        calls.append("text")
        return "pineapple"

    class Position(models.IntegerField):
        def pre_save(self, obj, add):
            calls.append("save")
            if kind == "index":
                return StrIndex(Value("pineapple"), Value("apple"), template="%(function)s(%(expressions)s)")
            if kind == "year":
                return ExtractYear(Value(date(2020, 1, 1)), function="extract")
            count = models.Func(
                Value(3),
                Value(4),
                function="ARRAY",
                template="cardinality(%(function)s[%(expressions)s])",
                output_field=models.IntegerField(),
            )
            if kind == "nested":
                # An operand bound before a later unsupported SQL variant must
                # not run again when rendering the complete expression.
                word = Value(lazy(text, str)(), output_field=models.TextField())
                return Greatest(Length(word), count)
            return count

    class Entry(models.Model):
        position = Position()
        revision = models.IntegerField()

        class Meta:
            app_label = "worker_write"

    def compiler():
        query = InsertQuery(Entry)
        query.insert_values(
            [Entry._meta.get_field(name) for name in ("position", "revision")],
            [Entry(position=0, revision=Value(2) + Value(4))],
        )
        return query.get_compiler(connection=postgres)

    expected = compiler().as_sql()
    expected_calls = calls.copy()
    assert expected_calls == (["save", "text"] if kind == "nested" else ["save"])
    calls.clear()
    active = compiler()
    assert compile_statement(active) is None
    assert calls == []
    assert compile_statement(active, extensions=True) == expected
    assert calls == expected_calls
    assert postgres.connection is None
