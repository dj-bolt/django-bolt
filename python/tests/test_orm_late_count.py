"""Honor a converter installed while PostgreSQL is returning COUNT(*)."""

from __future__ import annotations

import pytest
from django.db import models
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models import Count
from django.db.models.expressions import Star

from django_bolt._orm_aggregates import count_result, count_state, standard_count


def unexpected(*args, **kwargs):
    raise AssertionError("A late change must not replay construction")


@pytest.mark.parametrize("target", ["expression", "field", "output", "backend"])
def test_count_converts_fetched_row_exactly_once(target, monkeypatch):
    wrapper = DatabaseWrapper({"OPTIONS": {}})
    seen = []

    def convert(value, expression, db):
        assert db is wrapper
        assert type(expression) is Count and expression.is_summary
        assert not expression.extra
        (star,) = expression.source_expressions
        assert type(star) is Star and star.is_summary
        expression.extra["seen"] = True
        expression.source_expressions.clear()
        seen.append(expression)
        return value + 10

    for _ in range(2):
        assert standard_count()
        state = count_state(type(wrapper.ops))
        with monkeypatch.context() as patch:
            if target == "field":
                patch.setattr(Count.output_field, "from_db_value", convert, raising=False)
            elif target == "output":
                field = models.IntegerField()
                field.from_db_value = convert
                patch.setattr(Count, "output_field", field)
            elif target == "expression":
                patch.setattr(Count, "get_db_converters", lambda _self, _db: [convert])
            else:
                patch.setattr(wrapper.ops, "get_db_converters", lambda _expr: [convert])
            patch.setattr(Count, "__init__", unexpected)
            patch.setattr(Count, "resolve_expression", unexpected)
            patch.setattr(Count, "__deepcopy__", unexpected, raising=False)
            assert count_result(state, [(1,)], wrapper) == 11
    assert len(seen) == 2
    assert seen[0] is not seen[1]
    assert wrapper.connection is None
