"""Resolved file columns expose a path to SQL and keep file handling on the worker."""

from __future__ import annotations

import asyncio

import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import Storage
from django.db import models
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models.sql import InsertQuery
from django.test.utils import isolate_apps

from django_bolt import _orm_native
from django_bolt._orm_resolved import compile_statement


@pytest.fixture
def postgres(monkeypatch):
    monkeypatch.setattr(_orm_native, "enabled", True)
    return DatabaseWrapper({"OPTIONS": {}})


@pytest.mark.parametrize("base", [models.FileField, models.ImageField])
@isolate_apps()
def test_file_wrapper_and_storage_run_once_on_worker(postgres, base):
    calls = []

    class LocalStorage(Storage):
        def exists(self, name):
            return False

        def _save(self, name, content):
            calls.append(("save", name, content.read()))
            return name

    class WrappedFile(base.attr_class):
        def __init__(self, instance, field, name):
            calls.append(("wrap", name))
            super().__init__(instance, field, name)

    class AttachmentField(base):
        attr_class = WrappedFile

    class Document(models.Model):
        attachment = AttachmentField(storage=LocalStorage())

        class Meta:
            app_label = "file_columns"

    def select():
        return Document.objects.filter(pk=3).query.get_compiler(connection=postgres)

    def insert():
        query = InsertQuery(Document)
        row = Document(attachment=ContentFile(b"contents", name="upload.png"))
        query.insert_values([Document._meta.get_field("attachment")], [row])
        return query.get_compiler(connection=postgres)

    read_sql = select().as_sql()
    write_sql = insert().as_sql()
    expected_calls = calls.copy()
    assert expected_calls.count(("save", "upload.png", b"contents")) == 1
    calls.clear()
    read, write = select(), insert()

    async def preview():
        assert compile_statement(read) == read_sql
        assert compile_statement(write) is None
        assert compile_statement(write, extensions=True) is None

    asyncio.run(preview())
    assert not calls
    assert compile_statement(write, extensions=True) == write_sql
    assert calls == expected_calls
    assert postgres.connection is None


@pytest.mark.parametrize("override", ["attr_class", "descriptor", "column"])
@isolate_apps()
def test_file_column_rejects_dynamic_metadata_before_invoking_hooks(postgres, monkeypatch, override):
    class WrappedFile(models.ImageField.attr_class):
        pass

    class AttachmentField(models.ImageField):
        attr_class = WrappedFile

    class Document(models.Model):
        attachment = AttachmentField()

        class Meta:
            app_label = "file_columns"

    def unexpected(*args):
        raise AssertionError("Compiling a file column accessed its descriptor")

    compiler = Document.objects.all().query.get_compiler(connection=postgres)
    if override == "attr_class":
        monkeypatch.setattr(AttachmentField, "attr_class", property(unexpected))
    elif override == "descriptor":
        monkeypatch.setattr(Document, "attachment", property(unexpected))
    else:
        monkeypatch.setattr(AttachmentField, "column", property(unexpected), raising=False)
    assert compile_statement(compiler) is None
    assert postgres.connection is None
