"""Compare cold ContentType lookups and SQL inspection against Django."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from django.contrib.contenttypes.fields import GenericForeignKey, GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import EmptyResultSet
from django.db import connections, models, router
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models.sql.query import Query
from django.test.utils import isolate_apps

from django_bolt import _orm_native, _orm_nested, _orm_resolved
from django_bolt._orm_eligibility import can_compile

from .orm_connections import local_connections


@pytest.fixture
def owner(monkeypatch):
    postgres = DatabaseWrapper({"OPTIONS": {}}, alias="default")
    monkeypatch.setattr(_orm_native, "enabled", True)
    monkeypatch.setattr(Query, "sql_with_params", _orm_nested.PARAMETERS[1])
    monkeypatch.setitem(local_connections, "default", postgres)
    monkeypatch.setattr(router, "routers", [])
    manager = ContentType.objects
    calls = []

    # Keep get_for_model(), its cache, alias selection and error handling
    # intact. Substitute only the two operations which open a cursor.
    def get(**fields):
        calls.append(("get", manager.db, fields))
        raise ContentType.DoesNotExist

    def create(**fields):
        calls.append(("create", manager.db, fields))
        return ContentType(id=42, **fields), True

    monkeypatch.setattr(manager, "_cache", {})
    monkeypatch.setattr(manager, "get", get)
    monkeypatch.setattr(manager, "get_or_create", create)
    with isolate_apps("tests"):

        class Entry(models.Model):
            content_type = models.ForeignKey(ContentType, models.CASCADE, db_column="type key")
            object_id = models.PositiveIntegerField()
            parent = GenericForeignKey()
            visible = models.BooleanField(null=True)
            name = models.TextField()

            class Meta:
                app_label = "tests"

        class Folder(models.Model):
            entries = GenericRelation(Entry, related_query_name="folder")
            title = models.TextField()

            class Meta:
                app_label = "tests"

        yield SimpleNamespace(db=postgres, folder=Folder, entry=Entry, manager=manager, calls=calls)
    assert postgres.connection is None


def _queries(owner):
    folders = owner.folder.objects
    matching = folders.filter(entries__name="a")
    return {
        "repeated": matching.filter(entries__name="b"),
        "exclude": folders.exclude(entries__visible=None),
        "reverse": owner.entry.objects.filter(folder__title="a"),
        "late": folders.order_by("entries__name"),
        "template": folders.filter(
            entries__name=models.Func(models.Value("ABC"), function="LOWER", template="LOWER(%(expressions)s)")
        ),
        "none": matching.none(),
        "empty_in": matching.filter(pk__in=[]),
        "exists": folders.filter(models.Exists(matching.none())),
        "projection": folders.annotate(found=models.Exists(matching)).values("found"),
        "empty_projection": folders.annotate(found=models.Exists(matching.filter(pk__in=[]))).values("found"),
    }


@pytest.mark.parametrize(
    "case",
    [
        "repeated",
        "exclude",
        "reverse",
        "late",
        "template",
        "none",
        "empty_in",
        "exists",
        "projection",
        "empty_projection",
    ],
)
def test_cold_joins_match_sql_manager_calls_and_metadata(owner, case):
    query = _queries(owner)[case].query
    expected = query.clone().get_compiler("default")
    try:
        statement = expected.as_sql()
    except EmptyResultSet:
        statement = None
    calls = owner.calls.copy()
    assert [name for name, alias, fields in calls] == ["get", "create"]
    owner.calls.clear()
    owner.manager.clear_cache()
    compiler = query.clone().get_compiler("default")
    assert not can_compile(compiler)
    assert _orm_resolved.compile_statement(compiler) is None
    assert not owner.calls
    if statement is None:
        with pytest.raises(EmptyResultSet):
            _orm_resolved.compile_statement(compiler, extensions=True)
    else:
        assert _orm_resolved.compile_statement(compiler, extensions=True) == statement
        assert [pair for expr, pair, alias in compiler.select] == [pair for expr, pair, alias in expected.select]
    assert owner.calls == calls
    assert owner.manager._cache["default"]["tests", "folder"].pk == 42
    # The same Query may be inspected again with a warm cache.
    assert can_compile(query.get_compiler("default"))
    assert owner.calls == calls


@pytest.mark.parametrize("empty", [True, False])
def test_exists_parameter_container_is_forwarded_through_wrappers(owner, empty):
    entries = owner.entry.objects.all()
    exists = models.Exists(entries.none() if empty else entries)
    query = owner.folder.objects.values(
        found=exists,
        missing=~exists,
        wrapped=models.ExpressionWrapper(exists, output_field=models.BooleanField()),
    ).query
    expected = query.clone().get_compiler("default")
    compiler = query.clone().get_compiler("default")
    assert _orm_resolved.compile_statement(compiler) == expected.as_sql()
    assert [pair for expr, pair, alias in compiler.select] == [pair for expr, pair, alias in expected.select]
    assert not owner.calls


def test_uninitialized_manager_index_and_two_database_aliases(owner, monkeypatch):
    other = DatabaseWrapper({"OPTIONS": {}}, alias="other")
    monkeypatch.setitem(connections.settings, "other", {"ENGINE": "django.db.backends.postgresql"})
    monkeypatch.setitem(local_connections, "other", other)
    query = owner.folder.objects.using("other").filter(entries__visible=True).query
    monkeypatch.delitem(vars(ContentType._meta), "managers_map", raising=False)
    compiler = query.clone().get_compiler("other")
    assert not can_compile(compiler)
    assert "managers_map" not in vars(ContentType._meta)
    assert not owner.calls
    result = _orm_resolved.compile_statement(compiler, extensions=True)
    assert result == query.clone().get_compiler("other").as_sql()
    # GenericRelation calls the unbound ContentType manager, even for an
    # outer SELECT compiled on "other". Public inspection also uses default.
    assert [alias for op, alias, fields in owner.calls] == ["default", "default"]
    assert set(owner.manager._cache) == {"default"}
    owner.manager.clear_cache()
    assert query.sql_with_params() == result
    assert str(query) == result[0] % result[1]
    assert len(owner.calls) == 4
    assert other.connection is None


def test_unused_and_trimmed_aliases_do_not_fill_the_cache(owner):
    unused = owner.folder.objects.all().query
    aliases = unused.setup_joins(["entries", "name"], owner.folder._meta, unused.get_initial_alias())
    unused.unref_alias(aliases.joins[-1])
    # In this exclusion Django already resolved the content type while
    # trimming the join. SQL inspection must not look it up again.
    trimmed = owner.folder.objects.exclude(entries__visible=True).query
    owner.calls.clear()
    owner.manager.clear_cache()
    for query in (unused, trimmed):
        expected = query.clone().get_compiler("default").as_sql()
        assert query.sql_with_params() == expected
    assert not owner.calls
    assert not owner.manager._cache


def test_denied_content_type_query_is_never_replayed(owner, monkeypatch):
    def denied(**fields):
        owner.calls.append(fields)
        raise PermissionError("No access to content types")

    monkeypatch.setattr(owner.manager, "get", denied)
    query = owner.folder.objects.filter(entries__name="a").filter(entries__name="b").query
    with pytest.raises(PermissionError, match="No access to content types"):
        query.sql_with_params()
    assert owner.calls == [{"app_label": "tests", "model": "folder"}]
    assert not owner.manager._cache


def test_cold_lookups_require_an_owned_wrapper_and_stock_hooks(owner, monkeypatch):
    query = owner.folder.objects.filter(entries__name="a").query
    orphan = query.get_compiler(connection=DatabaseWrapper({"OPTIONS": {}}))
    assert _orm_resolved.compile_statement(orphan, extensions=True) is None
    compiler = query.get_compiler("default")

    async def on_loop():
        return _orm_resolved.compile_statement(compiler, extensions=True)

    assert asyncio.run(on_loop()) is None

    def unexpected(*args, **kwargs):
        raise AssertionError("A custom relation or routing hook ran during preview.")

    for obj, name in (
        (owner.manager, "get_for_model"),
        (GenericRelation, "get_content_type"),
        (router, "db_for_read"),
    ):
        with monkeypatch.context() as patch:
            patch.setattr(obj, name, unexpected)
            assert _orm_resolved.compile_statement(compiler, extensions=True) is None
    assert not owner.calls


@pytest.mark.parametrize("source", ["generator", "alias", "template_context"])
def test_unknown_operands_are_never_replayed_after_a_cold_join(owner, source):
    executed = []

    def parameters():
        executed.append("generator")
        yield "TAG"

    class UserSQL(models.Func):
        def as_postgresql(self, compiler, connection):
            executed.append("alias")
            return "LOWER(%s)", ("TAG",)

    def query():
        qs = owner.folder.objects
        if source == "generator":
            value = models.expressions.RawSQL("LOWER(%s)", parameters())
        elif source == "alias":
            qs = qs.alias(custom=UserSQL(models.Value("TAG")))
            value = models.F("custom")
        else:
            # The PostgreSQL renderer can encounter unknown template
            # arguments after it has finished the FROM clause.
            value = models.Func(models.Value("TAG"), function="LOWER", extra_context="unused")
        return qs.filter(entries__name=value).query

    expected = query().get_compiler("default").as_sql()
    callbacks = executed.copy()
    lookups = owner.calls.copy()
    executed.clear()
    owner.calls.clear()
    owner.manager.clear_cache()
    assert query().sql_with_params() == expected
    assert executed == callbacks
    assert owner.calls == lookups
