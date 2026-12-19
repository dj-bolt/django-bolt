"""Compare ordering joins, alias reuse and delegate hooks with stock Django."""

from __future__ import annotations

import pytest
from django.core.exceptions import FieldError
from django.db import models
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models import F, FilteredRelation, Q
from django.db.models.fields import composite
from django.db.models.functions import Lower
from django.db.models.sql import compiler as compiler_module
from django.db.models.sql.query import Query
from django.db.models.sql.where import WhereNode
from django.test.utils import isolate_apps
from django.utils import tree

from django_bolt import _orm_native, _orm_resolved
from django_bolt._orm_eligibility import can_compile_query


@pytest.fixture
def library(monkeypatch):
    monkeypatch.setattr(_orm_native, "enabled", True)
    with isolate_apps("tests"):

        class Author(models.Model):
            name = models.CharField(max_length=30)

            class Meta:
                app_label = "tests"
                ordering = [Lower("name"), F("id")]

        class Genre(models.Model):
            title = models.TextField()
            rank = models.IntegerField()

            class Meta:
                app_label = "tests"
                ordering = ["-rank", "title"]

        class Book(models.Model):
            author = models.ForeignKey(Author, on_delete=models.CASCADE)
            title = models.TextField()
            genres = models.ManyToManyField(Genre, related_name="books")

            class Meta:
                app_label = "tests"
                ordering = ["author", F("title").desc(nulls_last=True)]

        class Edition(Book):
            class Meta:
                app_label = "tests"

        class Review(models.Model):
            book = models.ForeignKey(Book, on_delete=models.CASCADE)

            class Meta:
                app_label = "tests"

        yield {
            "local": lambda: Book.objects.order_by("title"),
            "explicit": lambda: Book.objects.order_by("author_id", "author__pk"),
            "default": lambda: Book.objects.order_by("-author"),
            "inherited": lambda: Edition.objects.order_by("book_ptr"),
            "nested": lambda: Review.objects.order_by("-book").reverse(),
            "reverse": lambda: Author.objects.order_by("book"),
            "many": lambda: Book.objects.filter(genres__isnull=False).order_by("genres", "pk"),
            "reverse_many": lambda: Genre.objects.order_by("-books"),
            "alias": lambda: Author.objects.alias(
                chosen=FilteredRelation("book", condition=Q(book__title__icontains="Rust"))
            ).order_by("chosen"),
        }


@pytest.mark.parametrize(
    "path", ["local", "explicit", "default", "inherited", "nested", "reverse", "many", "reverse_many", "alias"]
)
def test_related_ordering_and_repeat_compilation(library, path):
    connection = DatabaseWrapper({"OPTIONS": {}})
    expected = library[path]().query
    actual = library[path]().query
    for _ in range(2):
        sql = expected.get_compiler(connection=connection).as_sql()
        assert _orm_resolved.compile_statement(actual.get_compiler(connection=connection)) == sql
        assert actual.alias_map == expected.alias_map
        assert actual.alias_refcount == expected.alias_refcount
        assert actual.table_map == expected.table_map
    assert connection.connection is None


@isolate_apps("tests")
def test_cyclic_ordering_raises_without_leaking_speculative_aliases(monkeypatch):
    class Node(models.Model):
        parent = models.ForeignKey("self", null=True, on_delete=models.CASCADE)

        class Meta:
            app_label = "tests"
            ordering = ["parent"]

    monkeypatch.setattr(_orm_native, "enabled", True)
    query = Node.objects.filter(pk=42).query
    original = {name: list(aliases) for name, aliases in query.table_map.items()}
    compiler = query.get_compiler(connection=DatabaseWrapper({"OPTIONS": {}}))
    with pytest.raises(FieldError, match="Infinite loop caused by ordering"):
        _orm_resolved.compile_statement(compiler)
    assert query.table_map == original
    with pytest.raises(FieldError, match="Infinite loop caused by ordering"):
        _orm_resolved.render(compiler)


@pytest.mark.parametrize(
    ("owner", "name"),
    [
        (Query, "clone"),
        (Query, "get_meta"),
        (Query, "names_to_path"),
        (Query, "join"),
        (Query, "try_transform"),
        (WhereNode, "split_having_qualify"),
        (compiler_module, "select_related_descend"),
        (composite, "unnest"),
    ],
)
def test_query_hooks_keep_original_thread(library, monkeypatch, owner, name):
    def unexpected(*args, **kwargs):
        raise AssertionError("Eligibility called a custom query delegate.")

    query = library["many"]().query
    compiler = query.get_compiler(connection=DatabaseWrapper({"OPTIONS": {}}))
    assert can_compile_query(query, sql_only=True)
    monkeypatch.setattr(owner, name, unexpected)
    assert not can_compile_query(query, sql_only=True)
    assert _orm_resolved.compile_statement(compiler) is None


def test_replacing_tree_constructor_prevents_native_compilation(library, monkeypatch):
    def unexpected(*args, **kwargs):
        raise AssertionError("Native compilation called a custom node initializer.")

    compiler = library["local"]().query.get_compiler(connection=DatabaseWrapper({"OPTIONS": {}}))
    assert _orm_resolved.compile_statement(compiler) is not None
    monkeypatch.setattr(tree.Node, "__init__", unexpected)
    assert _orm_resolved.compile_statement(compiler) is None
