"""Django worker SELECT validation and application hooks on long relation paths."""

from __future__ import annotations

import pytest
from django.core.exceptions import FieldError
from django.db import models
from django.test.utils import isolate_apps

from django_bolt._orm_resolved import compile_statement

from . import test_orm_resolved_functions as functions

postgres = functions.postgres


@pytest.fixture
def nodes():
    with isolate_apps("tests"):

        class Node(models.Model):
            parent = models.ForeignKey("self", null=True, on_delete=models.CASCADE, related_name="+")
            title = models.TextField()

            class Meta:
                app_label = "tests"

        class Branch(Node):
            sibling = models.ForeignKey(Node, null=True, on_delete=models.CASCADE, related_name="+")

            class Meta:
                app_label = "tests"

        yield Node, Branch


def path(depth):
    return "__".join(["parent"] * depth)


@pytest.mark.parametrize("depth", [65, 520])
def test_deep_selection_alongside_implicit_parent_link(postgres, nodes, depth):
    _, branch = nodes

    def compiler():
        # Django already joined the concrete parent. It doesn't traverse
        # selections below the parent link or reject a scalar there.
        rows = branch.objects.filter(pk=1).select_related(path(depth), "node_ptr__title")
        return rows.query.get_compiler(connection=postgres)

    # Build fresh queries because cloning Django's selection at 520 levels
    # hits the Python recursion limit before either compiler runs.
    expected = compiler().as_sql()
    actual = compiler()
    mask = actual.query.select_related
    assert compile_statement(actual, extensions=True) == expected
    assert actual.query.select_related is mask
    assert mask["node_ptr"] == {"title": {}}
    assert expected[0].count(" JOIN ") == depth + 1
    assert postgres.connection is None


@pytest.mark.parametrize("name", ["missing", "title"])
def test_worker_reports_the_same_invalid_path_and_choices(postgres, nodes, name):
    node, _ = nodes

    def compiler():
        return node.objects.select_related(f"{path(74)}__{name}").query.get_compiler(connection=postgres)

    with pytest.raises(FieldError) as stock:
        compiler().as_sql()
    with pytest.raises(FieldError) as native:
        compile_statement(compiler(), extensions=True)
    assert native.value.args == stock.value.args
    assert postgres.connection is None


def test_worker_preview_of_deep_query_preserves_projection_callback(postgres, nodes):
    node, _ = nodes
    calls = []

    class Score(models.Func):
        output_field = models.IntegerField()

        def as_postgresql(self, compiler, connection):
            calls.append(compiler.query.select_related)
            return "%s", [42]

    def compiler():
        rows = node.objects.annotate(score=Score()).select_related(path(520))
        return rows.query.get_compiler(connection=postgres)

    expected = compiler().as_sql()
    assert len(calls) == 1
    calls.clear()
    actual = compiler()
    assert compile_statement(actual, extensions=True) == expected
    assert len(calls) == 1 and calls[0] is actual.query.select_related
    assert postgres.connection is None


def test_shared_selection_is_reusable_but_an_active_cycle_declines(postgres, nodes):
    _, branch = nodes

    def compiler():
        rows = branch.objects.select_related("parent__parent", "sibling__parent", "node_ptr__title")
        mask = rows.query.select_related
        mask["sibling"] = mask["parent"]
        return rows.query.get_compiler(connection=postgres)

    assert compile_statement(compiler(), extensions=True) == compiler().as_sql()
    cyclic = compiler()
    parent = cyclic.query.select_related["parent"]
    parent["parent"] = parent
    assert compile_statement(cyclic, extensions=True) is None
    assert cyclic.select is None


def test_ignored_selection_cannot_invoke_application_copy_hook(postgres, nodes):
    _, branch = nodes

    class Token:
        def __deepcopy__(self, memo):
            raise AssertionError("Selection validation invoked application code")

    rows = branch.objects.select_related("node_ptr__title")
    rows.query.select_related["node_ptr"]["title"]["invalid"] = Token()
    compiler = rows.query.get_compiler(connection=postgres)
    assert compile_statement(compiler, extensions=True) is None
    assert compiler.select is None


def test_worker_validation_does_not_invoke_custom_column_descriptor(postgres, nodes, monkeypatch):
    node, _ = nodes

    class Custom:
        def __get__(self, obj, owner=None):
            raise AssertionError("Selection validation invoked a custom descriptor")

    rows = node.objects.select_related(f"{path(72)}__title")
    compiler = rows.query.get_compiler(connection=postgres)
    monkeypatch.setattr(node, "title", Custom())
    assert compile_statement(compiler, extensions=True) is None
    assert compiler.select is None
