"""A temporary PostgreSQL customization should only affect queries made while it's active."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models import IntegerField, Value
from psycopg.types.range import Range

from django_bolt import (
    _orm_compiler,
    _orm_expressions,
    _orm_intercept,
    _orm_native,
    _orm_ranges,
    _orm_resolved_json,
    _orm_resolved_lookups,
)

from .test_models import Author, BlogPost
from .test_orm_differential import Item
from .test_orm_resolved_json import Document
from .test_orm_resolved_tuples import Location


def unexpected(*args, **kwargs):
    raise AssertionError("Eligibility must not call the override.")


@pytest.fixture(params=["cold", "warm"])
def exercise(monkeypatch, request):
    monkeypatch.setattr(_orm_native, "enabled", True)

    def check(factory, owner, name, override, accepts):
        factory.cache_clear()
        if request.param == "warm":
            assert accepts()
        with monkeypatch.context() as patch:
            patch.setattr(owner, name, override)
            assert not accepts()
            assert not accepts()
        assert accepts()
        assert accepts()

    return check


@pytest.fixture
def db_wrapper():
    return DatabaseWrapper({"OPTIONS": {}})


def test_json_backend(exercise, db_wrapper):
    node = Document.objects.filter(data__has_key="city").query.where.children[0]
    exercise(
        _orm_resolved_json._backend,
        type(db_wrapper.features),
        "has_native_json_field",
        False,
        lambda: _orm_resolved_json.json_guard(node, db_wrapper),
    )


def test_tuple_backend(exercise, db_wrapper):
    node = Location.objects.filter(pk=("DK", 4, 2)).query.where.children[0]
    exercise(
        _orm_resolved_lookups._tuple_guard,
        type(db_wrapper.features),
        "supports_tuple_lookups",
        False,
        lambda: _orm_resolved_lookups.tuple_columns(node, db_wrapper.features) is not None,
    )


@pytest.mark.parametrize("warm", [False, True])
@pytest.mark.parametrize("hook", ["backend", "foreign_key", "target", "restriction"])
def test_join_template_respects_live_hooks(db_wrapper, monkeypatch, warm, hook):
    query = Item.objects.select_related("owner").filter(label="one").query
    cache = _orm_compiler.SelectCache()

    def compiler():
        return query.clone().get_compiler(connection=db_wrapper)

    def no_match(lhs_table, lhs_field, rhs_table, rhs_field):
        return lhs_field.get_col(lhs_table), Value(None, output_field=IntegerField())

    original = compiler().as_sql()
    if warm:
        assert cache.compile(compiler()) == original
    with monkeypatch.context() as patch:
        field = Item._meta.get_field("owner")
        if hook == "backend":
            patch.setattr(db_wrapper.ops, "prepare_join_on_clause", no_match)
        elif hook == "foreign_key":
            patch.setattr(field, "db_type", lambda *_args, **_kwargs: "text")
        elif hook == "target":
            patch.setattr(field.target_field, "rel_db_type", lambda *_args, **_kwargs: "text")
        else:
            patch.setattr(type(field), "get_extra_restriction", lambda *_args: Value(False))
        changed = compiler().as_sql()
        assert original != changed
        assert cache.compile(compiler()) == changed
    assert cache.compile(compiler()) == original


@pytest.mark.parametrize("warm", [False, True])
@pytest.mark.parametrize("hook", ["as_sql", "as_postgresql"])
@pytest.mark.parametrize("table", ["base", "forward", "reverse"])
def test_select_template_respects_table_sql_overrides(db_wrapper, monkeypatch, warm, hook, table):
    if table == "reverse":
        query = Author.objects.filter(posts__title="Loops").order_by("pk").query
        alias = BlogPost._meta.db_table
    else:
        query = BlogPost.objects.filter(author__name="Ada").order_by("pk").query
        alias = (BlogPost if table == "base" else Author)._meta.db_table
    node = query.alias_map[alias]
    render = node.as_sql
    cache = _orm_compiler.SelectCache()

    def compiler():
        return query.clone().get_compiler(connection=db_wrapper)

    def override(compiler, connection):
        sql, params = render(compiler, connection)
        return sql + " /* custom table */", params

    original = compiler().as_sql()
    if warm:
        assert cache.compile(compiler()) == original
    with monkeypatch.context() as patch:
        patch.setattr(node, hook, override, raising=False)
        changed = compiler().as_sql()
        assert changed != original
        assert cache.compile(compiler()) == changed
    assert cache.compile(compiler()) == original


def test_lookup_operations(exercise, db_wrapper):
    exercise(
        _orm_resolved_lookups._backend,
        type(db_wrapper.ops),
        "date_trunc_sql",
        unexpected,
        lambda: _orm_resolved_lookups.ordinary(db_wrapper),
    )


def test_combined_expression(exercise, db_wrapper):
    exercise(
        _orm_expressions._operations,
        type(db_wrapper.ops),
        "combine_expression",
        unexpected,
        lambda: _orm_expressions.standard(db_wrapper),
    )


def test_grouping(exercise, db_wrapper):
    plan = SimpleNamespace(has_aggregates=True, has_functions=False, has_windows=False)
    exercise(
        _orm_expressions._features,
        type(db_wrapper.features),
        "allows_group_by_selected_pks_on_model",
        unexpected,
        lambda: _orm_expressions.backend_ok(plan, db_wrapper, ()),
    )


def test_schema_feature_overrides_stay_on_the_owner(db_wrapper):
    features = db_wrapper.features
    features.can_rollback_ddl = False
    assert _orm_intercept._ordinary_backend(db_wrapper, worker=True)
    assert not _orm_intercept._ordinary_backend(db_wrapper)
    features.can_rollback_ddl = object()
    assert not _orm_intercept._ordinary_backend(db_wrapper, worker=True)


def test_range_adapter(exercise):
    value = Range(1, 10)
    exercise(_orm_ranges._guard, Range, "lower", property(unexpected), lambda: _orm_ranges.endpoints(value, []))
