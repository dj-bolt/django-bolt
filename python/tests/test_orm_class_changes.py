"""Native hook checks must follow edits made after the first query."""

from __future__ import annotations

import gc
import sys
import warnings

import pytest
from django.db.models import lookups

from django_bolt import _core, _orm_schema, _orm_watch
from django_bolt._orm_hooks import constants
from tests.test_models import Tag


def test_lookup_class_and_instance_changes_are_independent(monkeypatch):
    _orm_watch.enable()
    schema = _orm_schema.schema_for(Tag)
    index = schema.names.index("name")
    keys = ((index, "exact"),)
    field = Tag._meta.get_field("name")

    class Hook:
        def __get__(self, obj, owner):
            raise AssertionError("Checking the hook must not bind it")

    assert schema.accepts(keys)
    assert schema.can_filter(keys)
    # These two checks can share a class dictionary. Both must invalidate
    # on each change, even when a replacement keeps the same dictionary size.
    for method in ("as_sql", "as_postgresql", "get_prep_lookup"):
        with monkeypatch.context() as patch:
            patch.setattr(lookups.Exact, method, Hook(), raising=False)
            assert not schema.can_filter(keys)
            assert not schema.accepts(keys)
        assert schema.accepts(keys)
        assert schema.can_filter(keys)

    with monkeypatch.context() as patch:
        patch.setattr(field, "instance_lookups", {"exact": lookups.Contains}, raising=False)
        assert not schema.accepts(keys)
        assert not schema.can_filter(keys)
    assert schema.accepts(keys)
    assert schema.can_filter(keys)


def test_shared_check_does_not_hide_module_changes():
    _orm_watch.enable()

    class Compiler:
        method = object()

    expected = Compiler.method
    mapping = {"compiler": Compiler}
    rows = (constants(Compiler, ("custom",), method=expected), constants(mapping, compiler=Compiler))
    first = _core._OrmGuard(rows)
    second = _core._OrmGuard(rows)
    assert first.unchanged() and second.unchanged()
    del first
    mapping["compiler"] = None
    assert not second.unchanged()
    mapping["compiler"] = Compiler
    assert second.unchanged()
    Compiler.method = object()
    assert not second.unchanged()
    Compiler.method = expected
    assert second.unchanged()
    Compiler.custom = None
    assert not second.unchanged()
    del Compiler.custom
    assert second.unchanged()


@pytest.mark.skipif(sys.implementation.name != "cpython", reason="CPython permits non-string class keys")
def test_class_keys_can_change_membership_without_a_dictionary_edit():
    _orm_watch.enable()

    # CPython 3.14.11 copies str subclasses to exact strings in type().
    # A non-string key keeps its own equality method in the class namespace.
    class Key:
        def __hash__(self):
            return hash("as_sql")

        def __eq__(self, other):
            return active and other == "as_sql"

    active = False
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", ".*non-string key", RuntimeWarning)
        cls = type("Lookup", (), {Key(): object()})
    guard = _core._OrmGuard((constants(cls, ("as_sql",)),))
    assert "as_sql" not in vars(cls)
    assert guard.unchanged()
    active = True
    assert "as_sql" in vars(cls)
    assert not guard.unchanged()
    active = False
    assert guard.unchanged()


def test_lookup_name_can_change_membership_without_a_dictionary_edit():
    _orm_watch.enable()

    class Name(str):
        __hash__ = str.__hash__

        def __eq__(self, other):
            return active and super().__eq__(other)

    active = False
    name = Name("as_sql")
    guard = _core._OrmGuard((constants(lookups.Exact, (name,)),))
    assert name not in vars(lookups.Exact)
    assert guard.unchanged()
    active = True
    assert name in vars(lookups.Exact)
    assert not guard.unchanged()
    active = False
    assert guard.unchanged()


def test_unobserved_rows_are_checked_across_a_large_guard(monkeypatch):
    _orm_watch.enable()
    method = lookups.Exact.as_sql
    fixed = constants(lookups.Exact, as_sql=method)
    values = [{} for _ in range(4)]
    rows = [fixed] * 132
    for index, data in zip((0, 63, 64, 131), values, strict=True):
        rows[index] = constants(data, ("as_sql",))
    guard = _core._OrmGuard(rows)
    assert guard.unchanged()
    for data in values:
        data["as_sql"] = object()
        assert not guard.unchanged()
        data.clear()
        assert guard.unchanged()
    with monkeypatch.context() as patch:
        patch.setattr(lookups.Exact, "as_sql", object())
        assert not guard.unchanged()
    assert guard.unchanged()


@pytest.mark.skipif(sys.version_info[:2] not in {(3, 12), (3, 13)}, reason="CPython dict watcher test API")
@pytest.mark.parametrize("warm", [True, False])
def test_class_change_during_watcher_error(monkeypatch, warm):
    capi = pytest.importorskip("_testcapi")
    if not hasattr(capi, "add_dict_watcher"):
        pytest.skip("No test dictionary watchers")

    class Custom:
        as_sql = object()

    _orm_watch.enable()
    lookup = lookups.Exact if warm else Custom
    rows = (constants(lookup, as_sql=lookup.as_sql),)
    guard = _core._OrmGuard(rows) if warm else None
    if warm:
        assert guard.unchanged()
    observed = []

    def check_during_write(error):
        nonlocal guard
        if guard is None:
            guard = _core._OrmGuard(rows)
        observed.append((str(error.exc_value), guard.unchanged()))

    # CPython reports watcher errors before the dictionary write.
    (namespace,) = gc.get_referents(vars(lookup))
    watcher = capi.add_dict_watcher(1)  # _testcapi's failing watcher
    try:
        capi.watch_dict(watcher, namespace)
        try:
            monkeypatch.setattr(sys, "unraisablehook", check_during_write)
            monkeypatch.setattr(lookup, "as_sql", object())
        finally:
            capi.unwatch_dict(watcher, namespace)
    finally:
        capi.clear_dict_watcher(watcher)
    assert observed == [("boom!", True)]
    assert not guard.unchanged()
