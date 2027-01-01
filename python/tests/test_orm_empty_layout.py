"""An elided statement still supplies the columns needed by Django's iterables."""

from __future__ import annotations

import pytest
from django.core.exceptions import EmptyResultSet
from django.db import models
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models.functions import RowNumber
from django.db.models.sql.query import Query

from django_bolt import _orm_native, _orm_nested, _orm_resolved

from .orm_connections import local_connections
from .test_orm_differential import Item


@pytest.fixture
def postgres(monkeypatch):
    monkeypatch.setattr(_orm_native, "enabled", True)
    return DatabaseWrapper({"OPTIONS": {}})


def _model_layout(info):
    if not info or not info.get("related_klass_infos"):
        return info
    # The reverse setter of a non-unique FK is a fresh no-op on each
    # compilation. Compare the relation cache it leaves on each object.
    (related,) = info["related_klass_infos"]
    parent, owner = Item(), Item()
    related["local_setter"](parent, owner)
    related["remote_setter"](owner, parent)
    assert parent._state.fields_cache == {"owner": owner}
    assert parent.owner is owner
    assert owner._state.fields_cache == {}
    metadata = {k: v for k, v in related.items() if k not in ("local_setter", "remote_setter")}
    return {**info, "related_klass_infos": [metadata]}


def _compare_empty(qs, connection, *, events=None):
    stock = qs.query.clone().get_compiler(connection=connection)
    actual = qs.query.clone().get_compiler(connection=connection)
    with pytest.raises(EmptyResultSet):
        stock.as_sql()
    if events is not None:
        expected = events.copy()
        events.clear()
    with pytest.raises(EmptyResultSet):
        _orm_resolved.compile_statement(actual, extensions=events is not None)
    if events is not None:
        assert events == expected
    assert actual.col_count == stock.col_count
    assert _model_layout(actual.klass_info) == _model_layout(stock.klass_info)
    assert actual.annotation_col_map == stock.annotation_col_map
    assert [(type(expr), pair, alias) for expr, pair, alias in actual.select] == [
        (type(expr), pair, alias) for expr, pair, alias in stock.select
    ]
    assert connection.connection is None


@pytest.mark.parametrize("kind", ["related", "subquery", "having", "window", "union", "slice"])
def test_elided_query_retains_its_own_projection(postgres, kind):
    items = Item.objects.order_by()
    empty = items.filter(pk__in=[])
    if kind == "related":
        qs = empty.select_related("owner")
    elif kind == "subquery":
        inner = items.filter(pk=models.OuterRef("owner_id"))
        qs = empty.annotate(first=models.Subquery(inner.values("label")[:1]), found=models.Exists(inner))
    elif kind == "having":
        qs = items.values("label").annotate(n=models.Count("*")).filter(n__in=[])
    elif kind == "window":
        qs = items.annotate(row=models.Window(RowNumber())).filter(row__in=[])
    elif kind == "union":
        qs = empty.union(empty)
    else:
        qs = items.values("label")[:0]
    _compare_empty(qs, postgres)


@pytest.mark.parametrize("kind", ["none", "having"])
def test_empty_select_retains_django_hook_order(postgres, kind):
    seen = []

    class Lower(models.Func):
        function = "LOWER"

        def as_postgresql(self, compiler, connection):
            seen.append(compiler.query.model)
            return super().as_sql(compiler, connection)

    qs = Item.objects.order_by().annotate(result=Lower("label"))
    qs = qs.values("result").annotate(total=models.Count("*")).filter(total__in=[]) if kind == "having" else qs.none()
    _compare_empty(qs, postgres, events=seen)
    # GROUP BY also compiles the selected grouping expression.
    assert seen == [Item] * (2 if kind == "having" else 1)


def test_hook_embeds_default_query_only_on_its_own_connection(postgres, monkeypatch):
    monkeypatch.setitem(local_connections, "default", postgres)
    monkeypatch.setattr(Query, "sql_with_params", _orm_nested.PARAMETERS[1])
    events = []

    class Initial(models.Func):
        def as_sql(self, compiler, connection, **kwargs):
            events.append((compiler.using, connection))
            return "%s", ("A",)

    class Inner(models.Func):
        def as_sql(self, compiler, connection, **kwargs):
            query = Item.objects.order_by().annotate(c=Initial("label")).values("c")[:1].query
            sql, params = query.sql_with_params()
            return f"({sql})", params

    query = Item.objects.annotate(result=Inner("label")).values("result").query
    stock = query.clone().get_compiler(connection=postgres).as_sql()
    assert events == [("default", postgres)]
    other = DatabaseWrapper({"OPTIONS": {}}, alias="other")
    render = _orm_resolved._embedded
    nested = []

    def observe(query, connection, **kwargs):
        nested.append(connection)
        return render(query, connection, **kwargs)

    monkeypatch.setattr(_orm_resolved, "_embedded", observe)
    for connection in (postgres, other):
        compiler = query.clone().get_compiler(connection=connection)
        assert _orm_resolved.compile_statement(compiler, extensions=True) == stock
    assert events == [("default", postgres)] * 3
    assert nested == [postgres]
    assert other.connection is postgres.connection is None
