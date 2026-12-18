"""Compare worker-owned ForeignObject restrictions, parameters and row maps with Django."""

from __future__ import annotations

import asyncio

import pytest
from django.core.exceptions import EmptyResultSet
from django.db import models
from django.db.models.lookups import Exact, StartsWith
from django.db.models.sql.datastructures import Join
from django.test.utils import isolate_apps

from django_bolt import _orm_extensions
from django_bolt._orm_eligibility import can_compile_query
from django_bolt._orm_resolved import compile_statement

from . import test_orm_resolved_functions as functions

postgres = functions.postgres


@pytest.fixture
def texts():
    calls = []

    class LanguageClause:
        def __init__(self, alias, language):
            self.alias, self.language = alias, language

        def as_sql(self, compiler, connection):
            raise AssertionError("The PostgreSQL hook has precedence")

        def as_postgresql(self, compiler, connection):
            assert compiler.col_count > 0
            assert compiler.connection is connection
            calls.append(("render", self.language))
            quote = getattr(compiler, "quote_name", compiler.quote_name_unless_alias)
            return f'{quote(self.alias)}."language" = %s', (self.language,)

    class Localized(models.ForeignObject):
        requires_unique_target = False

        def get_extra_restriction(self, alias, related_alias):
            calls.append(("resolve", self.name))
            return LanguageClause(alias, self.name)

    def language():
        return Localized(
            "Translation",
            from_fields=("id",),
            to_fields=("book",),
            related_name="+",
            on_delete=models.CASCADE,
            null=True,
        )

    with isolate_apps("tests"):

        class Book(models.Model):
            name = models.TextField()
            english = language()
            german = language()

            class Meta:
                app_label = "tests"

        class Special(Book):
            class Meta:
                app_label = "tests"

        class Translation(models.Model):
            book = models.ForeignKey(Book, on_delete=models.CASCADE)
            body = models.TextField()
            language = models.TextField()

            class Meta:
                app_label = "tests"

        yield Book, Special, calls


def test_unused_virtual_relation_is_never_traversed(postgres, texts):
    book, _, calls = texts
    rows = book.objects.filter(name="Python").order_by("pk")
    functions.check(postgres, rows)
    assert not can_compile_query(rows.only("name").query, sql_only=True)
    assert not can_compile_query(rows.select_related("english").query, sql_only=True)
    assert not can_compile_query(rows.order_by("english__body").query, sql_only=True)
    assert calls == []


@pytest.mark.parametrize("path", ["predicates", "related", "inherited", "both"])
def test_worker_custom_restrictions_preserve_join_order_and_parameters(postgres, texts, path):
    book, special, calls = texts
    rows = {
        "predicates": lambda: book.objects.filter(english__body="Hello", german__body="Hallo"),
        "related": lambda: book.objects.select_related("english", "german"),
        "inherited": lambda: special.objects.select_related("english"),
        "both": lambda: book.objects.select_related("english").filter(english__body="Hello"),
    }[path]()
    stock = rows.query.clone().get_compiler(connection=postgres)
    expected = stock.as_sql()
    expected_calls = calls.copy()
    calls.clear()
    compiler = rows.query.get_compiler(connection=postgres)

    async def on_loop():
        assert compile_statement(compiler) is None
        assert compile_statement(compiler, extensions=True) is None

    asyncio.run(on_loop())
    assert calls == []
    assert compile_statement(compiler, extensions=True) == expected
    assert calls == expected_calls
    assert compiler.col_count == stock.col_count
    assert compiler.where is rows.query.where
    assert compiler.select == stock.select
    assert compiler.klass_info["select_fields"] == stock.klass_info["select_fields"]
    assert postgres.connection is None


def test_worker_unsupported_shape_never_invokes_the_restriction(postgres, texts):
    book, _, calls = texts
    rows = book.objects.filter(english__body="Hello").union(book.objects.all())
    assert compile_statement(rows.query.get_compiler(connection=postgres), extensions=True) is None
    assert calls == []


def test_join_restriction_error_is_not_retried(postgres, texts, monkeypatch):
    book, _, calls = texts
    rows = book.objects.filter(english__body="Hello")
    field = book._meta.get_field("english")

    def own_restriction(alias, parent):
        calls.append(alias)
        raise ValueError("custom restriction")

    monkeypatch.setattr(field, "get_extra_restriction", own_restriction)
    with pytest.raises(ValueError, match="custom restriction"):
        compile_statement(rows.query.get_compiler(connection=postgres), extensions=True)
    assert len(calls) == 1


def test_empty_where_still_runs_join_restrictions_in_django_order(postgres, texts):
    book, _, calls = texts
    rows = book.objects.filter(english__body="Hello", pk__in=[])
    with pytest.raises(EmptyResultSet):
        rows.query.clone().get_compiler(connection=postgres).as_sql()
    expected_calls = calls.copy()
    calls.clear()
    with pytest.raises(EmptyResultSet):
        compile_statement(rows.query.clone().get_compiler(connection=postgres), extensions=True)
    assert calls == expected_calls


def test_declined_where_does_not_run_a_join_hook_twice(postgres, texts):
    book, _, calls = texts
    # A valid template whose SQL must be left to the original compiler.
    lower = models.Func("name", template="lower(%(expressions)s)")
    rows = book.objects.filter(Exact(lower, "django"), english__body="Hello")
    compiler = rows.query.get_compiler(connection=postgres)
    assert _orm_extensions.worker_query(compiler) is not None
    assert compile_statement(compiler, extensions=True) is None
    assert calls == []
    sql, params = compiler.as_sql()
    assert "lower(" in sql
    assert params == ("english", "django", "Hello")
    assert calls == [("resolve", "english"), ("render", "english")]


def test_declined_related_join_leaves_columns_and_aliases_untouched(postgres, texts):
    book, _, calls = texts
    lower = models.Func("name", template="lower(%(expressions)s)")
    rows = book.objects.select_related("english").filter(Exact(lower, "django"))
    query = rows.query
    compiler = query.get_compiler(connection=postgres)
    aliases = query.alias_map.copy()
    tables = {table: names.copy() for table, names in query.table_map.items()}
    counts = query.alias_refcount.copy()
    assert _orm_extensions.worker_query(compiler) is not None
    assert compile_statement(compiler, extensions=True) is None
    assert calls == []
    assert compiler.select is None
    assert compiler.klass_info is None
    assert compiler.annotation_col_map is None
    assert query.alias_map == aliases
    assert query.table_map == tables
    assert query.alias_refcount == counts
    sql, params = compiler.as_sql()
    assert "lower(" in sql
    assert params == ("english", "django")
    assert calls == [("resolve", "english"), ("render", "english")]


@pytest.mark.parametrize("hook", ["path", "join"])
def test_declines_replaced_join_delegates_without_calling_them(postgres, texts, monkeypatch, hook):
    book, _, calls = texts
    rows = book.objects.select_related("english")
    compiler = rows.query.get_compiler(connection=postgres)

    def unexpected(*args):
        raise AssertionError("Join delegate called before dispatch")

    if hook == "path":
        monkeypatch.setattr(type(book._meta.get_field("english")), "get_path_info", unexpected)
    else:
        monkeypatch.setattr(Join, "as_sql", unexpected)
    assert compile_statement(compiler, extensions=True) is None
    assert calls == []


@pytest.mark.parametrize("has_condition", [True, False])
@isolate_apps("tests")
def test_restriction_without_join_columns_matches_django(postgres, has_condition):
    class Descendants(models.ForeignObject):
        def get_joining_fields(self, reverse_join=False):
            return ()

        def get_extra_restriction(self, alias, related_alias):
            if not has_condition:
                return None
            field = self.model._meta.get_field("slug")
            return StartsWith(field.get_col(alias), field.get_col(related_alias))

    class Page(models.Model):
        slug = models.TextField(unique=True)
        descendants = Descendants(
            "self",
            from_fields=("slug",),
            to_fields=("slug",),
            on_delete=models.CASCADE,
        )

        class Meta:
            app_label = "tests"

    rows = Page.objects.filter(descendants__id=3)
    stock = rows.query.clone().get_compiler(connection=postgres)
    actual = rows.query.clone().get_compiler(connection=postgres)
    if has_condition:
        assert compile_statement(actual, extensions=True) == stock.as_sql()
    else:
        with pytest.raises(ValueError) as expected_error:
            stock.as_sql()
        with pytest.raises(ValueError) as actual_error:
            compile_statement(actual, extensions=True)
        assert actual_error.value.args == expected_error.value.args


@pytest.mark.parametrize("lookup", ["english", "unknown"])
@pytest.mark.parametrize("scope", ["class", "instance"])
def test_options_override_never_runs_in_join_preflight(postgres, texts, monkeypatch, lookup, scope):
    book, _, calls = texts
    rows = book.objects.select_related(lookup)
    compiler = rows.query.get_compiler(connection=postgres)

    def unexpected(*args, **kwargs):
        raise AssertionError("a replaced options hook ran during validation")

    target = book._meta if scope == "instance" else type(book._meta)
    monkeypatch.setattr(target, "get_field", unexpected)
    assert compile_statement(compiler) is None
    assert compile_statement(compiler, extensions=True) is None
    assert calls == []
