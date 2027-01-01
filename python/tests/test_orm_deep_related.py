"""A long explicit select_related path is independent of Query.max_depth."""

from __future__ import annotations

import pytest
from django.db import models
from django.db.backends.postgresql.base import DatabaseWrapper
from django.test.utils import isolate_apps

from django_bolt import _orm_native, _orm_resolved

from .test_orm_resolved import check


class ChainNode(models.Model):
    parent = models.ForeignKey("self", null=True, related_name="+", on_delete=models.CASCADE)

    class Meta:
        app_label = "deep_related"


@pytest.fixture(autouse=True)
def enabled(monkeypatch):
    monkeypatch.setattr(_orm_native, "enabled", True)


def path(depth, relation="parent"):
    return "__".join([relation] * depth)


@pytest.mark.parametrize("depth", [64, 69, 128])
def test_explicit_self_relation_compiles_every_requested_join(depth):
    rows = ChainNode.objects.filter(pk=9).select_related(path(depth))
    check(rows)
    db = DatabaseWrapper({"OPTIONS": {}})
    compiler = rows.query.get_compiler(connection=db)
    sql, _ = _orm_resolved.compile_statement(compiler)
    assert sql.count(" LEFT OUTER JOIN ") == depth
    info = compiler.klass_info
    for index in range(depth + 1):
        assert info["model"] is ChainNode
        assert info["select_fields"] == [index * 2, index * 2 + 1]
        if index < depth:
            (info,) = info["related_klass_infos"]
    assert not info["related_klass_infos"]
    assert db.connection is None


def test_deep_selection_remains_read_only_across_compilations():
    db = DatabaseWrapper({"OPTIONS": {}})
    depth = 520

    def compiler():
        # Construct independent queries. Django's general-purpose clone
        # deep-copies dictionaries recursively and can hit Python's limit.
        rows = ChainNode.objects.filter(pk=1).select_related(path(depth))
        return rows.query.get_compiler(connection=db)

    expected = compiler().as_sql()
    native = compiler()
    selection = native.query.select_related
    assert _orm_resolved.compile_statement(native) == expected
    assert _orm_resolved.compile_statement(native) == expected
    assert native.query.select_related is selection
    for _ in range(depth):
        assert tuple(selection) == ("parent",)
        selection = selection["parent"]
    assert selection == {}
    assert db.connection is None


def test_siblings_follow_all_forward_and_reverse_descendants():
    with isolate_apps("tests"):

        class Branch(models.Model):
            parent = models.ForeignKey("self", null=True, related_name="+", on_delete=models.CASCADE)
            sibling = models.OneToOneField("self", null=True, related_name="previous", on_delete=models.CASCADE)

            class Meta:
                app_label = "tests"

        # The recursive descent order determines alias numbering, even
        # though select_related() receives these names in the opposite order.
        check(Branch.objects.select_related("previous__parent", "sibling", path(68)))
        check(Branch.objects.select_related(path(68, "previous"), "parent"))


def test_implicit_traversal_preserves_the_query_depth_setting():
    with isolate_apps("tests"):

        class Link(models.Model):
            parent = models.ForeignKey("self", related_name="+", on_delete=models.CASCADE)

            class Meta:
                app_label = "tests"

        rows = Link.objects.all()
        rows.query.select_related = True
        rows.query.max_depth = 68
        check(rows)


def test_shared_branch_is_reusable_but_an_active_cycle_declines():
    with isolate_apps("tests"):

        class Pair(models.Model):
            left = models.ForeignKey("self", null=True, related_name="+", on_delete=models.CASCADE)
            right = models.ForeignKey("self", null=True, related_name="+", on_delete=models.CASCADE)

            class Meta:
                app_label = "tests"

        rows = Pair.objects.all()
        shared = {"left": {}}
        rows.query.select_related = {"left": shared, "right": shared}
        check(rows)
        shared["left"] = shared
        compiler = rows.query.get_compiler(connection=DatabaseWrapper({"OPTIONS": {}}))
        assert _orm_resolved.compile_statement(compiler, checked=True) is None
        assert compiler.select is None
