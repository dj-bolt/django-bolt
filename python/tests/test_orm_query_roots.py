"""Only a pristine SELECT can start a native branch without a Query clone."""

from __future__ import annotations

import pytest
from django.db.models import F, Q
from django.db.models.sql.query import Query
from django.db.models.sql.where import WhereNode
from django.utils import tree

from django_bolt import _orm_root, _orm_schema
from tests.test_models import Author, BlogPost


def test_unmodified_django_queries_and_their_clones():
    for source in (Query(Author), Author.objects.all().query, Author.objects.using("other").query):
        for query in (source, source.clone(), source.chain()):
            assert _orm_root.untouched(query, Author)
            assert not _orm_root.untouched(query, BlogPost)
            assert not _orm_root.untouched(query, None)


def test_field_resolution_never_calls_a_custom_comparison(monkeypatch):
    schema = _orm_schema.schema_for(Author)
    options = vars(Author._meta)
    columns = Author._meta._forward_fields_map.copy()
    assert schema.resolves_fields()

    class CollidingName:
        def __hash__(self):
            return hash("name")

        def __eq__(self, other):
            raise AssertionError("Field validation must not invoke key comparisons.")

    with monkeypatch.context() as patch:
        patch.setitem(options, "_forward_fields_map", columns)
        assert schema.resolves_fields()
        columns[CollidingName()] = columns.pop("name")
        assert not schema.resolves_fields()
        patch.setitem(options, "_forward_fields_map", None)
        assert not schema.resolves_fields()
        patch.delitem(options, "_forward_fields_map")
        assert schema.resolves_fields()
        assert "_forward_fields_map" not in options
    assert schema.resolves_fields()


def test_no_empty_root_for_existing_query_operations():
    rows = BlogPost.objects.all()
    for derived in (
        rows.filter(author_id=1),
        rows.none(),
        rows.order_by(),
        rows.reverse(),
        rows.distinct(),
        rows.select_related("author"),
        rows.select_for_update(),
        rows.defer("content"),
        rows.only("pk"),
        rows.extra(tables=["unused"]),
        rows.alias(renamed=F("title")),
        rows.values("title"),
        rows[:2],
        rows.union(rows),
    ):
        assert not _orm_root.untouched(derived.query, BlogPost)
    assert _orm_root.untouched(rows.query, BlogPost)


def test_recheck_each_branch_even_if_the_query_object_is_reused():
    source = Query(Author)
    assert _orm_root.untouched(source, Author)
    source.add_q(Q(name="Ada"))
    assert not _orm_root.untouched(source, Author)
    source.clear_where()
    # A previously allocated alias still belongs to the original query.
    assert not _orm_root.untouched(source, Author)


@pytest.mark.parametrize(
    ("owner", "name", "replacement"),
    [
        (Query, "default_cols", False),
        (Query, "default_ordering", False),
        (Query, "select_for_update", True),
        (Query, "low_mark", 1),
        (Query, "deferred_loading", (frozenset({"name"}), True)),
        (Query, "can_filter", lambda _self: False),
        (Query, "clear_ordering", lambda _self, **_opts: None),
        (Query, "_setup_query", lambda _self: None),
        (WhereNode, "clone", lambda _self: None),
        (WhereNode, "create", classmethod(lambda _cls, **_opts: None)),
        (tree.Node, "create", classmethod(lambda _cls, **_opts: None)),
    ],
)
def test_late_query_defaults_and_cloning_hooks(monkeypatch, owner, name, replacement):
    source = Query(Author)
    assert _orm_root.untouched(source, Author)
    with monkeypatch.context() as patch:
        patch.setattr(owner, name, replacement, raising=False)
        assert not _orm_root.untouched(source, Author)
    assert _orm_root.untouched(source, Author)


@pytest.mark.parametrize("attr", ["children", "connector", "negated", "clone", "unknown"])
def test_do_not_interpret_replacements_for_empty_where_attributes(attr):
    class Unexpected:
        def __bool__(self):
            raise AssertionError("called bool on user data")

        def __eq__(self, other):
            raise AssertionError("compared user data")

    query = Query(Author)
    setattr(query.where, attr, Unexpected())
    assert not _orm_root.untouched(query, Author)


def test_do_not_interpret_custom_query_containers():
    class AliasMap(dict):
        def __len__(self):
            raise AssertionError("inspected custom aliases")

    query = Query(Author)
    query.alias_map = AliasMap()
    assert not _orm_root.untouched(query, Author)
    query.alias_map = {}
    query.extra_precondition = True
    assert not _orm_root.untouched(query, Author)
    assert not _orm_root.untouched(Query(Author, alias_cols=False), Author)


@pytest.mark.parametrize("name", ["low_mark", "order_by", "select_for_update", "base_table", "extra_select"])
def test_query_defaults_are_inspected_without_binding_descriptors(monkeypatch, name):
    class Unexpected:
        def __get__(self, instance, owner):
            raise AssertionError("inspected an application descriptor")

        def __bool__(self):
            raise AssertionError("interpreted an application value")

        def __eq__(self, other):
            raise AssertionError("compared an application value")

    source = Query(Author)
    assert _orm_root.untouched(source, Author)
    with monkeypatch.context() as patch:
        patch.setattr(Query, name, Unexpected())
        assert not _orm_root.untouched(source, Author)
    assert _orm_root.untouched(source, Author)


@pytest.mark.parametrize("on_where", [False, True])
def test_filter_checks_do_not_hash_application_metadata(on_where):
    class Marker:
        locked = False

        def __hash__(self):
            if self.locked:
                raise AssertionError("Inspected an application key")
            return 1

    query = Query(Author)
    marker = Marker()
    vars(query.where if on_where else query)[marker] = "trace"
    marker.locked = True
    assert not _orm_root.ordinary_filter_target(query)
