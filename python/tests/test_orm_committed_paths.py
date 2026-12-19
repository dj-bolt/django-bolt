"""Only already-committed file names can pass the SQL-only write guard."""

from __future__ import annotations

import asyncio

import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import Storage
from django.db import models
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models.sql import InsertQuery, UpdateQuery
from django.test.utils import isolate_apps

from django_bolt import _orm_intercept, _orm_native
from django_bolt._orm_eligibility import can_compile, can_compile_query, dispatch_checks
from django_bolt._orm_resolved import compile_statement


@pytest.fixture
def backend(monkeypatch):
    monkeypatch.setattr(_orm_native, "enabled", True)
    return DatabaseWrapper({"OPTIONS": {}})


class NoStorage(Storage):
    def _save(self, *args, **kwargs):
        raise AssertionError("Unexpected upload")

    def exists(self, *args, **kwargs):
        raise AssertionError("Unexpected storage check")

    def _open(self, *args, **kwargs):
        raise AssertionError("Unexpected file read")


def document(base, **kwargs):
    class Document(models.Model):
        path = base(storage=NoStorage(), **kwargs)

        class Meta:
            app_label = "committed_paths"

    return Document


def compiler(connection, row, operation):
    model = type(row)
    field = model._meta.get_field("path")
    if operation == "insert":
        query = InsertQuery(model)
        query.insert_values([field], [row])
    else:
        query = model.objects.filter(pk=42).query.chain(UpdateQuery)
        query.add_update_values({"path": vars(row)["path"]})
    return query.get_compiler(connection=connection)


@pytest.mark.parametrize("base", [models.FileField, models.ImageField])
@pytest.mark.parametrize("operation", ["insert", "update"])
@pytest.mark.parametrize("name", ["files/π.csv", None, ""])
@isolate_apps()
def test_committed_file_sql_and_state(backend, base, operation, name):
    model = document(base)
    row = model(path=name)
    path = row.path
    before = vars(path).copy()
    original = compiler(backend, row, operation).as_sql()
    statement = compiler(backend, row, operation)

    async def render():
        assert not can_compile_query(statement.query)
        assert can_compile(statement)
        assert compile_statement(statement) == original

    asyncio.run(render())
    assert vars(row)["path"] is path
    assert vars(path) == before
    assert backend.connection is None


@pytest.mark.parametrize("operation", ["insert", "update"])
@pytest.mark.parametrize(
    "override",
    ["uncommitted", "dimensions", "name", "field", "descriptor", "attr_class", "as_sql", "str", "bool", "value"],
)
@isolate_apps()
def test_decline_file_with_dynamic_behavior(backend, monkeypatch, operation, override):
    def unexpected(*args, **kwargs):
        raise AssertionError("Unexpected file hook")

    class CustomPath(str):
        __str__ = __bool__ = unexpected

    class CustomFile(models.FileField.attr_class):
        __str__ = unexpected

    if override == "dimensions":
        model = document(models.ImageField, width_field="width")
        row = model(path=None)
    else:
        model = document(models.FileField)
        row = model(path="ready.csv")
    field = model._meta.get_field("path")
    if override == "uncommitted":
        row.path = ContentFile(b"upload", name="pending.csv")
    if override == "value":
        row.path = CustomFile(row, field, "custom.csv")
    path = row.path
    statement = compiler(backend, row, operation)
    if override == "name":
        path.name = CustomPath("dynamic.csv")
    elif override == "field":
        monkeypatch.setattr(field, "get_db_prep_save", unexpected)
    elif override == "descriptor":
        monkeypatch.setattr(model, "path", property(unexpected))
    elif override == "attr_class":
        monkeypatch.setattr(models.FileField, "attr_class", property(unexpected))
    elif override == "as_sql":
        monkeypatch.setattr(path, "as_sql", unexpected, raising=False)
    elif override == "str":
        monkeypatch.setattr(type(path), "__str__", unexpected)
    elif override == "bool":
        monkeypatch.setattr(type(path), "__bool__", unexpected)

    async def decline():
        assert not can_compile(statement)
        assert compile_statement(statement) is None

    asyncio.run(decline())
    assert backend.connection is None


@isolate_apps()
def test_mixed_insert_does_not_touch_any_file(backend):
    model = document(models.FileField)
    uploaded, pending = model(path="uploaded"), model(path=ContentFile(b"data", name="todo"))
    path = uploaded.path
    query = InsertQuery(model)
    query.insert_values([model._meta.get_field("path")], [uploaded, pending])
    statement = query.get_compiler(connection=backend)

    async def decline():
        assert compile_statement(statement) is None

    asyncio.run(decline())
    assert uploaded.path is path
    assert type(vars(pending)["path"]) is ContentFile
    assert backend.connection is None


@pytest.mark.parametrize("operation", ["insert", "update"])
@pytest.mark.parametrize("change", ["uploaded", "descriptor", "str", "field_access", "field_type"])
@pytest.mark.parametrize("native", [True, False])
@isolate_apps()
def test_recheck_file_before_render_after_dispatch(backend, operation, change, native, monkeypatch):
    def unexpected(*args, **kwargs):
        raise AssertionError("File hook ran after preflight")

    model = document(models.FileField)
    row = model(path="committed")
    path = row.path
    statement = compiler(backend, row, operation)
    before = vars(statement).copy()
    checks = dispatch_checks(statement)
    assert checks is not None and not checks.lease and checks.recheck_files
    assert vars(statement) == before
    monkeypatch.setattr(_orm_native, "enabled", native)
    if change == "uploaded":
        path._file = ContentFile(b"pending", name="upload.bin")
        path._committed = False
    elif change == "descriptor":
        monkeypatch.setattr(model, "path", property(unexpected))
    elif change == "field_type":

        class CustomField(models.FileField):
            pre_save = get_db_prep_save = unexpected

        monkeypatch.setattr(path.field, "__class__", CustomField)
    elif change == "field_access":
        monkeypatch.setattr(models.FileField, "__getattribute__", unexpected)
    else:
        monkeypatch.setattr(type(path), "__str__", unexpected)

    async def decline():
        assert _orm_intercept._compile(statement, None, backend, checks.recheck_files) is None

    asyncio.run(decline())
    assert backend.connection is None


@pytest.mark.parametrize("operation", ["insert", "update"])
@isolate_apps()
def test_disabled_native_leaves_committed_wrapper_on_owner(backend, operation, monkeypatch):
    model = document(models.FileField)
    row = model(path="ready")
    path = row.path
    statement = compiler(backend, row, operation)
    expected = statement.as_sql()
    monkeypatch.setattr(_orm_native, "enabled", False)
    assert dispatch_checks(statement) is None
    assert _orm_intercept._Execution(statement, True).as_sql() == expected
    assert _orm_intercept._Execution(statement, True, local=True).as_sql() == expected
    assert vars(row)["path"] is path
    assert backend.connection is None
