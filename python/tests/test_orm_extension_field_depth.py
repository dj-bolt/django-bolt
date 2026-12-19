"""Deep filters preserve column conversion and worker-only key preparation."""

from __future__ import annotations

import json

import pytest
from django.db import models
from django.db.models import Q
from django.db.models.expressions import Ref
from django.db.models.sql.where import WhereNode
from django.test.utils import isolate_apps

from django_bolt import _orm_extension_fields
from django_bolt._orm_resolved import compile_statement

from . import test_orm_converter_columns as columns
from . import test_orm_resolved_keys as keys

postgres = columns.postgres


@pytest.fixture
def key_calls(monkeypatch):
    calls = []
    monkeypatch.setattr(keys.Bucket._meta.pk, "calls", calls, raising=False)
    return calls


def nested(leaf, count=96):
    # Alternating connectors keeps Django from flattening the expression.
    for i in range(count):
        sibling = Q(pk=i + 1)
        leaf = leaf | sibling if i % 2 else leaf & sibling
    return leaf


@pytest.mark.parametrize("joined", [False, True])
def test_deep_converter_filter_preserves_selected_field(postgres, joined):
    field = columns.Item._meta.get_field("description")
    if joined:
        rows = columns.Line.objects.select_related("item").filter(nested(Q(item__description__isnull=True)))
    else:
        rows = columns.Item.objects.filter(nested(Q(description__isnull=False))).values("description", "number")
    stock = rows.query.clone().get_compiler(connection=postgres)
    native = rows.query.clone().get_compiler(connection=postgres)
    assert compile_statement(native, extensions=True) == stock.as_sql()
    assert field.calls == []
    actual = columns.converted_row(native, field)
    assert len(field.calls) == 1
    assert actual == columns.converted_row(stock, field)
    assert "loaded soap" in actual[0]
    assert postgres.connection is None


@isolate_apps("tests")
def test_deep_json_path_preserves_the_decoder(postgres):
    decoded = []

    class Decoder(json.JSONDecoder):
        def decode(self, value, *args, **kwargs):
            decoded.append(value)
            return super().decode(value, *args, **kwargs)

    class Document(models.Model):
        payload = models.JSONField(decoder=Decoder)

        class Meta:
            app_label = "tests"

    path = "__".join(["payload", *(["key"] * 80), "isnull"])
    rows = Document.objects.filter(**{path: False}).values("payload")
    stock = rows.query.clone().get_compiler(connection=postgres)
    native = rows.query.clone().get_compiler(connection=postgres)
    assert compile_statement(native, extensions=True) == stock.as_sql()
    assert not decoded
    raw = '{"value": 42}'
    for compiler in (native, stock):
        converters = compiler.get_converters([compiler.select[0][0]])
        assert list(compiler.apply_converters([(raw,)], converters)) == [[{"value": 42}]]
    assert decoded == [raw, raw]
    assert postgres.connection is None


@pytest.mark.parametrize("many", [False, True])
def test_deep_key_filter_preserves_adapter_and_parameter_order(postgres, key_calls, many):
    first, second = keys.Key("first"), keys.Key("second")
    leaf = Q(bucket__in=[first, second, first]) if many else Q(bucket=first)
    rows = keys.Row.objects.filter(nested(leaf)).order_by("pk")
    expected = rows.query.clone().get_compiler(connection=postgres).as_sql()
    expected_calls = key_calls.copy()
    key_calls.clear()
    compiler = rows.query.get_compiler(connection=postgres)
    assert compile_statement(compiler) is None
    assert not key_calls
    assert compile_statement(compiler, extensions=True) == expected
    assert key_calls == expected_calls
    assert [obj for obj, _, _ in key_calls] == ([first, second] if many else [first])
    assert postgres.connection is None


def test_deep_key_failure_runs_adapter_once(postgres, key_calls):
    bad = keys.Key("bad")
    query = keys.Row.objects.filter(nested(Q(bucket=bad))).query
    with pytest.raises(ValueError, match="missing external key"):
        compile_statement(query.get_compiler(connection=postgres), extensions=True)
    assert key_calls == [(bad, postgres, True)]


def test_shared_group_preserves_repeated_key_uses(postgres, key_calls):
    obj = keys.Key("same")
    query = keys.Row.objects.filter(nested(Q(bucket=obj), count=4)).query
    branch = query.where.children[0]
    assert type(branch) is WhereNode
    query.where.children.append(branch)
    expected = query.clone().get_compiler(connection=postgres).as_sql()
    key_calls.clear()
    assert compile_statement(query.get_compiler(connection=postgres), extensions=True) == expected
    assert key_calls == [(obj, postgres, True)] * 2
    assert query.where.children[0] is query.where.children[-1] is branch


@pytest.mark.parametrize("change", ["cycle", "descriptor", "malformed", "reference", "sibling"])
def test_unsafe_tree_declines_before_any_adapter(postgres, key_calls, monkeypatch, change):
    query = keys.Row.objects.filter(nested(Q(bucket=keys.Key("never")))).query
    compiler = query.get_compiler(connection=postgres)
    group = query.where.children[0]
    assert type(group) is WhereNode
    if change == "cycle":
        group.children.append(query.where)
    elif change == "descriptor":
        monkeypatch.setattr(WhereNode, "children", property(columns.forbidden), raising=False)
    elif change == "malformed":
        group.children = tuple(group.children)
    elif change == "reference":
        ref = Ref("recursive", query.where)
        ref.source = ref
        query.annotations["recursive"] = ref
    else:
        monkeypatch.setattr(query.where.children[-1], "as_sql", columns.forbidden)
    assert _orm_extension_fields.worker_query(compiler) is None
    assert not key_calls
    assert postgres.connection is None
