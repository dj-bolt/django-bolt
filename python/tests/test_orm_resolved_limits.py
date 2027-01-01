"""A worker's PostgreSQL IN limit and transform hooks must run together."""

from __future__ import annotations

from unittest.mock import Mock

import pytest
from django.db import models
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models.functions import JSONObject, Lower
from django.test.utils import register_lookup

from django_bolt import _orm_native, _orm_postgres, _orm_resolved

from .test_orm_resolved_json import Document


class BilateralLower(Lower):
    bilateral = True


@pytest.fixture
def postgres(monkeypatch):
    monkeypatch.setattr(_orm_native, "enabled", True)
    wrapper = DatabaseWrapper({"OPTIONS": {}})
    wrapper.ops.max_in_list_size = Mock(return_value=2)
    return wrapper


def compiler(query, postgres):
    return query.clone().get_compiler(connection=postgres)


def bilateral(values):
    with register_lookup(models.CharField, BilateralLower):
        return Document.objects.filter(label__lower__in=values).values("data__missing", "label")


@pytest.mark.parametrize("values", [["a"], ["a", "b", "a"], ["b", "a", "c", "d", "e"]])
@pytest.mark.parametrize("custom", [False, True])
def test_worker_preserves_backend_batching_and_parameter_order(postgres, values, custom):
    rows = bilateral(values) if custom else Document.objects.filter(label__in=values)
    query = rows.filter(pk__in=[3, 2, 3, 4, 1]).query
    expected = compiler(query, postgres).as_sql()
    hook = postgres.ops.max_in_list_size
    calls = hook.call_count
    hook.reset_mock()
    assert _orm_postgres.integer_adapters(postgres, ()) is None
    assert _orm_resolved.compile_statement(compiler(query, postgres)) is None
    hook.assert_not_called()
    actual = _orm_resolved.compile_statement(compiler(query, postgres), extensions=True)
    assert actual == expected
    assert hook.call_count == calls > 0


def test_worker_preserves_parameterless_bilateral_transform_error(postgres):
    query = bilateral([None, "first", "second"]).query
    with pytest.raises(ValueError) as expected:
        compiler(query, postgres).as_sql()
    hook = postgres.ops.max_in_list_size
    calls = hook.call_count
    hook.reset_mock()
    with pytest.raises(ValueError) as actual:
        _orm_resolved.compile_statement(compiler(query, postgres), extensions=True)
    assert actual.value.args == expected.value.args
    assert hook.call_count == calls > 0


@pytest.mark.parametrize("placement", ["expression", "order", "subquery"])
def test_unmasked_in_predicate_declines_before_backend_hook(postgres, placement):
    rows = Document.objects.filter(label__in=["a", "b", "c"])
    expr = models.Case(models.When(pk__in=[1, 2, 3], then=1), default=0)
    if placement == "expression":
        rows = rows.annotate(hit=expr)
    elif placement == "order":
        rows = rows.order_by(expr)
    else:
        rows = rows.annotate(hit=models.Exists(Document.objects.filter(pk__in=[1, 2, 3])))
    assert _orm_resolved.compile_statement(compiler(rows.query, postgres), extensions=True) is None
    postgres.ops.max_in_list_size.assert_not_called()


@pytest.mark.asyncio
async def test_backend_batch_hook_never_runs_on_the_loop(postgres):
    query = bilateral(["a", "b", "c"]).query
    assert _orm_resolved.compile_statement(compiler(query, postgres), extensions=True) is None
    postgres.ops.max_in_list_size.assert_not_called()


def test_batch_hook_does_not_authorize_another_backend_override(postgres):
    postgres.ops.lookup_cast = Mock(side_effect=AssertionError("unexpected backend callback"))
    query = bilateral(["a", "b", "c"]).query
    assert _orm_resolved.compile_statement(compiler(query, postgres), extensions=True) is None
    postgres.ops.max_in_list_size.assert_not_called()
    postgres.ops.lookup_cast.assert_not_called()


def test_backend_batch_error_is_not_retried(postgres):
    postgres.ops.max_in_list_size.side_effect = RuntimeError("backend limit unavailable")
    query = Document.objects.filter(pk__in=[1, 2]).query
    with pytest.raises(RuntimeError, match="backend limit unavailable"):
        _orm_resolved.compile_statement(compiler(query, postgres), extensions=True)
    postgres.ops.max_in_list_size.assert_called_once_with()


def test_missing_server_version_does_not_open_a_connection(postgres):
    del postgres.ops.max_in_list_size
    postgres.ensure_connection = Mock(side_effect=AssertionError("unexpected database connection"))
    query = Document.objects.annotate(item=JSONObject(key="label")).query
    assert _orm_resolved.compile_statement(compiler(query, postgres)) is None
    postgres.ensure_connection.assert_not_called()
    assert postgres.connection is None
