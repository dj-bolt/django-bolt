"""Django application hooks still control reads built on the event loop."""

from __future__ import annotations

import pytest
from django.db.models import F, Q, QuerySet, sql
from django.db.models.options import Options
from django.db.models.sql.query import Query
from django.db.models.sql.where import NothingNode, WhereNode
from django.db.transaction import TransactionManagementError
from django.utils import tree

from django_bolt import BoltAPI
from tests.test_models import Author

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check

pytestmark = pytest.mark.postgres
on_loop = pg.on_loop


def test_filtered_child_and_get_honor_lookup_rewrites(on_loop, monkeypatch):
    shared = Author.objects.using(pg.ALIAS)
    original = Query.resolve_lookup_value
    api = BoltAPI()

    def rewrite(query, value, *args, **kwargs):
        return original(query, "Bob" if value == "Ada" else value, *args, **kwargs)

    @api.get("/read")
    async def read():
        for parent in (shared, Author.objects.using(pg.ALIAS)):
            with monkeypatch.context() as patch:
                patch.setattr(Query, "resolve_lookup_value", rewrite)
                child = parent.filter(name="Ada")
                assert (await parent.aget(name="Ada")).name == "Bob"
            # The rewrite belongs to the child and survives removing the hook.
            assert [row.name async for row in child] == ["Bob"]
            assert (await parent.aget(name="Ada")).name == "Ada"
        with monkeypatch.context() as patch:
            source = shared.query
            patch.setattr(source, "resolve_lookup_value", rewrite.__get__(source))
            assert (await shared.aget(name="Ada")).name == "Bob"
        return {"ok": True}

    check(api)


@pytest.mark.parametrize("override", ["class", "instance", "columns", "pk"])
def test_read_resolves_field_names_when_the_filter_is_added(on_loop, monkeypatch, override):
    shared = Author.objects.using(pg.ALIAS)
    opts = Author._meta
    fields = opts._forward_fields_map
    original = Options.get_field
    api = BoltAPI()

    def redirect(self, name):
        if self is opts and name == "name":
            name = "email"
        return original(self, name)

    @api.get("/read")
    async def read():
        assert (await shared.aget(name="Ada")).name == "Ada"
        for parent in (shared, Author.objects.using(pg.ALIAS)):
            with monkeypatch.context() as patch:
                if override == "class":
                    patch.setattr(Options, "get_field", redirect)
                elif override == "instance":
                    patch.setattr(opts, "get_field", redirect.__get__(opts))
                else:
                    patch.setitem(fields, opts.pk.name if override == "pk" else "name", fields["email"])
                keyword = {"pk" if override == "pk" else "name": "bob@example.com"}
                child = parent.filter(**keyword)
                assert (await parent.aget(**keyword)).name == "Bob"
            # Django bound the field in filter(), before the mapping changed back.
            assert (await child.aget()).name == "Bob"
            assert (await parent.aget(name="Ada")).name == "Ada"
        return {"ok": True}

    check(api)


def test_application_validation_errors_are_eager(on_loop, monkeypatch):
    shared = Author.objects.using(pg.ALIAS)
    api = BoltAPI()

    def reject(*args, **kwargs):
        raise ValueError("application validation")

    def filtered(qs):
        return qs.filter(name="Ada")

    def projected(qs):
        return qs.values("name")

    @api.get("/read")
    async def read():
        for owner, name, operation in (
            (Query, "check_filterable", filtered),
            (Query, "check_related_objects", filtered),
            (Query, "solve_lookup_type", filtered),
            (Query, "promote_joins", filtered),
            (Query, "demote_joins", filtered),
            (WhereNode, "add", filtered),
            (tree.Node, "add", filtered),
            (tree.Node, "__bool__", filtered),
            (Query, "clear_deferred_loading", projected),
            (Query, "clear_select_fields", projected),
            (Query, "set_annotation_mask", projected),
            (Query, "set_extra_mask", projected),
            (Query, "add_fields", projected),
            (Query, "check_alias", projected),
            (Query, "setup_joins", lambda qs: qs.annotate(copy=F("name"))),
            (Query, "names_to_path", lambda qs: qs.order_by("name")),
        ):
            fresh = Author.objects.using(pg.ALIAS)
            with monkeypatch.context() as patch:
                patch.setattr(owner, name, reject)
                for parent in (shared, fresh):
                    with pytest.raises(ValueError, match="application validation"):
                        operation(parent)
        return {"ok": True}

    check(api)


def test_filter_does_not_read_the_parents_result_cache(on_loop, monkeypatch):
    parent = Author.objects.using(pg.ALIAS)
    api = BoltAPI()

    class Cache:
        def __get__(self, instance, owner):
            if instance is parent:
                raise AssertionError("filter() inspected its parent's cache")
            return self if instance is None else vars(instance)["_result_cache"]

        def __set__(self, instance, value):
            vars(instance)["_result_cache"] = value

    @api.get("/read")
    async def read():
        with monkeypatch.context() as patch:
            patch.setattr(QuerySet, "_result_cache", Cache(), raising=False)
            child = parent.filter(name="Ada")
            assert (await parent.aget(name="Ada")).name == "Ada"
        assert [row.name async for row in child] == ["Ada"]
        return {"ok": True}

    check(api)


def test_query_defaults_apply_to_shared_and_fresh_reads(on_loop, monkeypatch):
    shared = Author.objects.using(pg.ALIAS)
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for parent in (shared, Author.objects.using(pg.ALIAS)):
            with monkeypatch.context() as patch:
                patch.setattr(Query, "order_by", ("-name",))
                rows = parent.filter(name__in=["Ada", "Bob"])
                assert [row.name async for row in rows] == ["Bob", "Ada"]

        for parent in (shared, Author.objects.using(pg.ALIAS)):
            with monkeypatch.context() as patch:
                patch.setattr(Query, "low_mark", 1)
                with pytest.raises(TypeError, match="slice"):
                    parent.filter(name="Ada")
                with pytest.raises(TypeError, match="slice"):
                    await parent.aget(name="Ada")

        for parent in (shared, Author.objects.using(pg.ALIAS)):
            with monkeypatch.context() as patch:
                patch.setattr(Query, "select_for_update", True)
                with pytest.raises(TransactionManagementError):
                    await parent.aget(name="Ada")
            assert (await parent.aget(name="Ada")).name == "Ada"
        return {"ok": True}

    check(api)


def test_query_constructor_predicates_survive_restoring_django(on_loop, monkeypatch):
    class ScopedQuery(Query):
        def __init__(self, model, *args, **kwargs):
            super().__init__(model, *args, **kwargs)
            self.add_q(Q(name="Bob"))

    api = BoltAPI()

    @api.get("/read")
    async def read():
        with monkeypatch.context() as patch:
            patch.setattr(sql, "Query", ScopedQuery)
            scoped = Author.objects.using(pg.ALIAS)
        # A constructor's predicate must be applied even when the class is
        # restored before anyone evaluates or derives another queryset.
        assert (await scoped.aget()).name == "Bob"
        assert [row async for row in scoped.filter(name="Ada")] == []
        with pytest.raises(Author.DoesNotExist):
            await scoped.aget(name="Ada")
        assert (await Author.objects.using(pg.ALIAS).aget(name="Ada")).name == "Ada"
        return {"ok": True}

    check(api)


def test_custom_q_construction_controls_filters_and_exclusions(on_loop, monkeypatch):
    shared = Author.objects.using(pg.ALIAS)
    api = BoltAPI()

    @api.get("/read")
    async def read():
        for parent in (shared, Author.objects.using(pg.ALIAS)):
            with monkeypatch.context() as patch:
                patch.setattr(Q, "default", "OR")
                rows = parent.filter(name="Ada", email="bob@example.com")
                with pytest.raises(Author.MultipleObjectsReturned):
                    await parent.aget(name="Ada", email="bob@example.com")
            assert [row.name async for row in rows.order_by("name")] == ["Ada", "Bob"]

        with monkeypatch.context() as patch:
            patch.setattr(Q, "connectors", ())
            with pytest.raises(ValueError, match="connector"):
                shared.filter(name="Ada")
            with pytest.raises(ValueError, match="connector"):
                await shared.aget(name="Ada")

        for owner, name, replacement, expected in (
            (Q, "negate", lambda _self: None, ["Ada"]),
            (Q, "copy", lambda _self: Q(name="Bob"), ["Ada", "Cy"]),
            (tree.Node, "copy", lambda _self: Q(name="Bob"), ["Ada", "Cy"]),
        ):
            for parent in (shared, Author.objects.using(pg.ALIAS)):
                with monkeypatch.context() as patch:
                    patch.setattr(owner, name, replacement)
                    rows = parent.exclude(name="Ada")
                assert [row.name async for row in rows.order_by("name")] == expected
        return {"ok": True}

    check(api)


def test_queryset_assignment_hooks_can_scope_a_fresh_read(on_loop, monkeypatch):
    """A queryset can attach its default scope when Django assigns the initial Query."""

    class ScopedQuery:
        def __set__(self, instance, value):
            if type(value) is Query and not value.where:
                value.add_q(Q(name="Bob"))
            vars(instance)["_query"] = value

        def __get__(self, instance, owner):
            return self if instance is None else vars(instance)["_query"]

    initialize = WhereNode.__init__

    def empty(where, *args, **kwargs):
        initialize(where, *args, **kwargs)
        where.children.append(NothingNode())

    api = BoltAPI()

    @api.get("/read")
    async def read():
        with monkeypatch.context() as patch:
            patch.setattr(QuerySet, "_query", ScopedQuery(), raising=False)
            rows = Author.objects.using(pg.ALIAS)
        with monkeypatch.context() as patch:
            patch.setattr(WhereNode, "__init__", empty)
            missing = Author.objects.all()
        assert (await rows.aget()).name == "Bob"
        assert not await rows.filter(name="Ada").aexists()
        assert not await missing.using(pg.ALIAS).aexists()
        return {"ok": True}

    check(api)
