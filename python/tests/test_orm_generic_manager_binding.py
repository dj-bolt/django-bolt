"""Inspect generic joins when Django has discarded both manager indexes."""

from __future__ import annotations

import pytest
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.db import router
from django.db.models.options import Options
from django.test.utils import override_settings

from django_bolt._orm_eligibility import can_compile
from django_bolt._orm_resolved import compile_statement

from . import test_orm_generic_inspection as inspection

owner = inspection.owner


def _expire_managers(owner, monkeypatch):
    # Django will copy this declaration on first access to ContentType.objects.
    # Keep the fixture's no-I/O operations and cache on that copy as well.
    declared = vars(vars(ContentType)["objects"])["manager"]
    for name in ("get", "get_or_create", "_cache"):
        monkeypatch.setattr(declared, name, getattr(owner.manager, name))
    for index in ("managers", "managers_map"):
        monkeypatch.delitem(vars(ContentType._meta), index)
    return declared


@pytest.mark.parametrize("case", ["repeated", "exclude", "projection", "late"])
@pytest.mark.parametrize("cached", [False, True])
def test_generic_join_after_registry_cache_expiry(owner, monkeypatch, case, cached):
    query = inspection._queries(owner)[case].query
    stock = query.clone().get_compiler("default").as_sql()
    lookups = owner.calls.copy()
    assert [op for op, _, _ in lookups] == ["get", "create"]
    if not cached:
        owner.manager.clear_cache()
    owner.calls.clear()
    compiler = query.clone().get_compiler("default")
    declared = _expire_managers(owner, monkeypatch)
    assert not can_compile(compiler)
    assert compile_statement(compiler) is None
    assert owner.calls == []
    assert "managers" not in vars(ContentType._meta)
    assert "managers_map" not in vars(ContentType._meta)

    assert compile_statement(compiler, extensions=True) == stock
    assert "managers_map" in vars(ContentType._meta)
    assert ContentType.objects is not declared
    assert can_compile(query.get_compiler("default"))
    assert query.sql_with_params() == stock
    assert str(query) == stock[0] % stock[1]
    assert owner.calls == ([] if cached else lookups)


@pytest.mark.parametrize("override", ["copy", "reduce", "index", "managers", "lookup", "local"])
def test_nonstandard_manager_resolution_declines_without_binding(owner, monkeypatch, override):
    compiler = owner.folder.objects.filter(entries__name="tag").query.get_compiler("default")
    declared = _expire_managers(owner, monkeypatch)

    def unexpected(*args, **kwargs):
        raise AssertionError("Generic join validation ran an application hook")

    if override == "copy":
        monkeypatch.setattr(type(declared), "__copy__", unexpected, raising=False)
    elif override == "reduce":
        monkeypatch.setattr(declared, "__reduce_ex__", unexpected)
    elif override == "index":
        monkeypatch.setattr(Options, "managers_map", property(unexpected))
    elif override == "managers":
        monkeypatch.setattr(Options, "managers", property(unexpected))
    elif override == "lookup":
        monkeypatch.setattr(declared, "get_for_model", unexpected)
    else:
        monkeypatch.setattr(ContentType._meta, "local_managers", [declared, declared])
    assert compile_statement(compiler, extensions=True) is None
    assert "managers" not in vars(ContentType._meta)
    assert "managers_map" not in vars(ContentType._meta)
    assert not owner.calls


def test_initial_binding_error_on_repeated_join_is_not_replayed(owner, monkeypatch):
    compiler = inspection._queries(owner)["repeated"].query.get_compiler("default")
    declared = _expire_managers(owner, monkeypatch)

    def denied(**fields):
        owner.calls.append(fields)
        raise PermissionError("No access to content types")

    monkeypatch.setattr(declared, "get", denied)
    with pytest.raises(PermissionError, match="No access to content types"):
        compile_statement(compiler, extensions=True)
    assert owner.calls == [{"app_label": "tests", "model": "folder"}]
    assert not owner.manager._cache


@pytest.mark.parametrize("cached", [False, True])
@override_settings(DATABASE_ROUTERS=[])
def test_sql_inspection_before_first_router_access(owner, monkeypatch, cached):
    query = inspection._queries(owner)["repeated"].query
    stock = query.clone().get_compiler("default").as_sql()
    lookups = owner.calls.copy()
    if not cached:
        owner.manager.clear_cache()
    owner.calls.clear()
    compiler = query.clone().get_compiler("default")
    monkeypatch.delitem(vars(router), "routers", raising=False)
    monkeypatch.setitem(vars(router), "_routers", None)
    monkeypatch.delitem(vars(settings), "DATABASE_ROUTERS", raising=False)

    assert not can_compile(compiler)
    assert compile_statement(compiler) is None
    assert "routers" not in vars(router)
    assert "DATABASE_ROUTERS" not in vars(settings)
    assert not owner.calls
    assert compile_statement(compiler, extensions=True) == stock
    assert vars(router)["routers"] == []
    assert can_compile(query.get_compiler("default"))
    assert owner.calls == ([] if cached else lookups)


@pytest.mark.parametrize("source", ["router_property", "setting_property", "configured", "unresolved", "iterable"])
def test_uninitialized_custom_router_is_never_evaluated(owner, monkeypatch, source):
    compiler = owner.folder.objects.filter(entries__name="tag").query.get_compiler("default")
    monkeypatch.delitem(vars(router), "routers")
    monkeypatch.setitem(vars(router), "_routers", None)

    def unexpected(*args, **kwargs):
        raise AssertionError("Generic join validation ran a routing hook")

    class Routes:
        __iter__ = __bool__ = unexpected

    if source == "router_property":
        monkeypatch.setattr(type(router), "routers", property(unexpected))
    elif source == "setting_property":
        monkeypatch.setattr(type(settings), "DATABASE_ROUTERS", property(unexpected), raising=False)
    elif source == "configured":
        monkeypatch.setitem(vars(settings), "DATABASE_ROUTERS", ["application.ReadRouter"])
    elif source == "unresolved":
        monkeypatch.setitem(vars(router), "_routers", ["application.ReadRouter"])
    else:
        monkeypatch.setitem(vars(router), "_routers", Routes())
    assert compile_statement(compiler, extensions=True) is None
    assert "routers" not in vars(router)
    assert not owner.calls
