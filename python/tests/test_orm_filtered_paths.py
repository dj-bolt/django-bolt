"""Late resolution of FilteredRelation conditions and alias paths."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from django.contrib.contenttypes.fields import GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.db import models, router
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models import F, FilteredRelation, Q, Value
from django.db.models.functions import Greatest
from django.db.models.lookups import GreaterThan
from django.db.transaction import TransactionManagementError
from django.test.utils import isolate_apps, register_lookup

from django_bolt import _orm_native
from django_bolt._orm_eligibility import can_compile
from django_bolt._orm_resolved import compile_statement

from .orm_connections import local_connections


@pytest.fixture
def tables(monkeypatch):
    db = DatabaseWrapper({"OPTIONS": {}}, alias="default")
    monkeypatch.setattr(_orm_native, "enabled", True)
    monkeypatch.setitem(local_connections, "default", db)
    monkeypatch.setattr(router, "routers", [])
    monkeypatch.setattr(ContentType.objects, "_cache", {})
    with isolate_apps("tests"):

        class Note(models.Model):
            content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
            object_id = models.PositiveIntegerField()
            score = models.IntegerField()

            class Meta:
                app_label = "tests"

        class Team(models.Model):
            rating = models.IntegerField()
            code = models.TextField(unique=True)
            notes = GenericRelation(Note, related_query_name="team")
            labels = models.ManyToManyField(Note, related_name="teams")
            details = models.JSONField(default=dict)

            class Meta:
                app_label = "tests"

        class Player(models.Model):
            team = models.ForeignKey(Team, on_delete=models.CASCADE, to_field="code", related_name="players")
            score = models.IntegerField()
            joined = models.DateField()

            class Meta:
                app_label = "tests"

        yield SimpleNamespace(team=Team, player=Player, note=Note)
    assert db.connection is None


def _compare(rows):
    query = rows.query
    aliases = tuple(query.alias_map)
    control = query.clone()
    candidate = query.clone()
    for _ in range(2):
        stock = control.get_compiler("default")
        expected = stock.as_sql()
        compiler = candidate.get_compiler("default")
        actual = compile_statement(compiler, extensions=not can_compile(compiler))
        assert actual == expected
        assert [type(value) for value in actual[1]] == [type(value) for value in expected[1]]
        assert [pair for expr, pair, alias in compiler.select] == [pair for expr, pair, alias in stock.select]
        assert tuple(candidate.alias_map) == tuple(control.alias_map)
        assert candidate.alias_refcount == control.alias_refcount
        assert tuple(query.alias_map) == aliases


@pytest.mark.parametrize(
    "condition",
    [
        Q(players__score__gte=F("rating")),
        Q(players__score__gte=Greatest(F("rating") + 1, Value(5))),
        Q(players__score__in=[1, 4, 6]),
        Q(players__score__in=[F("rating"), Value(4)]),
        Q(players__score__in=range(3, 7)),
        Q(players__score__range=(F("rating"), F("rating") + 3)),
        Q(players__joined__year__gte=2024),
        Q(GreaterThan(F("players__score"), F("rating"))),
        Q(players__score__gte=F("players__pk")),
    ],
)
@pytest.mark.parametrize("selection", [True, False])
def test_filter_operands_and_join_reuse(tables, condition, selection):
    rows = tables.team.objects.alias(match=FilteredRelation("players", condition=condition))
    rows = rows.select_related("match") if selection else rows.filter(match__isnull=False).order_by("-match__score")
    _compare(rows.filter(rating__gt=0))


def test_chained_filtered_names_resolve_against_the_first_join(tables):
    rows = tables.team.objects.alias(
        players_above=FilteredRelation("players", condition=Q(players__score__gte=F("rating")))
    ).alias(current=FilteredRelation("players_above__team", condition=Q(players_above__team__rating__gte=3)))
    _compare(rows.select_related("current"))
    _compare(rows.order_by("current__pk"))


def test_two_filters_on_one_reverse_alias_keep_independent_joins(tables):
    condition = Q(players__team=tables.team(pk=42, code="active"))
    rows = tables.team.objects.alias(chosen=FilteredRelation("players", condition=condition))
    filtered = rows.filter(chosen__score__gte=4).filter(chosen__score__lt=9)
    _compare(filtered)
    _compare(filtered.order_by("chosen__pk"))
    _compare(filtered.select_related("chosen"))


def test_generic_aliases_in_both_directions_use_the_actual_content_type(tables):
    ContentType.objects._add_to_cache("default", ContentType(id=77, app_label="tests", model="team"))
    for model, name, condition in (
        (tables.team, "notes", Q(notes__score__gt=F("rating"))),
        (tables.note, "team", Q(team__rating__gt=2)),
    ):
        rows = model.objects.alias(selected=FilteredRelation(name, condition=condition))
        _compare(rows.order_by("selected__pk"))
        _compare(rows.select_related("selected"))


@pytest.mark.parametrize("lookup", ["isnull", "in", "exact"])
def test_direct_lookup_on_the_relation_itself(tables, lookup):
    ContentType.objects._add_to_cache("default", ContentType(id=77, app_label="tests", model="team"))
    team = tables.team(pk=4, code="a")
    note = tables.note(pk=7)
    for model, name, target in (
        (tables.team, "players", tables.player(pk=2, team=team)),
        (tables.player, "team", team),
        (tables.team, "labels", note),
        (tables.note, "teams", team),
        (tables.team, "notes", note),
    ):
        suffix, operand = {"isnull": ("__isnull", False), "in": ("__in", [target]), "exact": ("", target)}[lookup]
        relation = FilteredRelation(name, condition=Q(**{name + suffix: operand}))
        rows = model.objects.alias(chosen=relation)
        _compare(rows.select_related("chosen"))
        _compare(rows.order_by("chosen__pk"))


def test_json_rhs_retains_the_postgresql_adapter_and_payload(tables):
    payload = {"nested": {"name": "a_%"}}
    relation = FilteredRelation("team", condition=Q(team__details__contains=payload))
    query = tables.player.objects.alias(chosen=relation).select_related("chosen").query
    expected_sql, (expected,) = query.clone().get_compiler("default").as_sql()
    sql, (actual,) = compile_statement(query.get_compiler("default"))
    assert sql == expected_sql
    assert type(actual) is type(expected)
    assert actual.obj == expected.obj == payload


def test_model_rhs_reads_the_current_to_field_but_never_fetches_a_deferred_key(tables, monkeypatch):
    team = tables.team(pk=42, code="first")
    relation = FilteredRelation("players", condition=Q(players__team=team))
    rows = tables.team.objects.alias(active=relation).select_related("active")
    _compare(rows)
    team.code = "second"
    _compare(rows)
    del team.code
    monkeypatch.setattr(team, "refresh_from_db", _unexpected)
    assert compile_statement(rows.query.get_compiler("default"), extensions=True) is None


@pytest.mark.parametrize("autocommit", [True, False])
@pytest.mark.parametrize("generic", [True, False])
def test_filtered_row_locks_consult_the_real_owner(tables, monkeypatch, autocommit, generic):
    calls = []

    def get(**fields):
        calls.append(fields)
        return ContentType(id=47, **fields)

    manager = ContentType.objects
    monkeypatch.setattr(manager, "get", get)
    if generic:
        relation = FilteredRelation("notes", condition=Q(notes__score__gt=F("rating")))
    else:
        relation = FilteredRelation("players", condition=Q(players__score__gt=F("players__pk")))
    query = tables.team.objects.alias(chosen=relation).select_related("chosen").select_for_update(of=("self",)).query
    compiler = query.get_compiler("default")
    stock = query.clone().get_compiler("default")
    assert not can_compile(compiler, leased=True)
    # Simulate the two states without opening a driver connection.
    with monkeypatch.context() as patch:
        patch.setattr(compiler.connection, "get_autocommit", lambda: autocommit)
        if autocommit:
            with pytest.raises(TransactionManagementError) as expected:
                stock.as_sql()
            manager.clear_cache()
            with pytest.raises(TransactionManagementError) as actual:
                compile_statement(compiler, extensions=True)
            assert str(actual.value) == str(expected.value)
        else:
            statement = stock.as_sql()
            manager.clear_cache()
            assert compile_statement(compiler, extensions=True) == statement
    assert calls == ([{"app_label": "tests", "model": "team"}] * 2 if generic else [])


def _unexpected(*args, **kwargs):
    raise AssertionError("Validation called an application hook.")


def test_late_lookups_and_expression_overrides_remain_guarded(tables, monkeypatch):
    class CustomGreater(GreaterThan):
        as_sql = _unexpected

    relation = FilteredRelation("players", condition=Q(players__score__gt=F("rating")))
    rows = tables.team.objects.alias(chosen=relation).select_related("chosen")
    query = rows.query
    _compare(rows)
    with register_lookup(tables.player._meta.get_field("score"), CustomGreater):
        assert compile_statement(query.get_compiler("default")) is None
        assert compile_statement(query.get_compiler("default"), extensions=True) is None
    condition = query._filtered_relations["chosen"].condition
    with monkeypatch.context() as patch:
        patch.setattr(condition.children[0][1], "resolve_expression", _unexpected)
        assert compile_statement(query.get_compiler("default")) is None
        assert compile_statement(query.get_compiler("default"), extensions=True) is None
    _compare(rows)


def test_lazy_iterable_is_never_unpacked_during_eligibility(tables):
    class Choices:
        __iter__ = _unexpected

    relation = FilteredRelation("players", condition=Q(players__score__in=Choices()))
    query = tables.team.objects.alias(chosen=relation).order_by("chosen__pk").query
    assert compile_statement(query.get_compiler("default")) is None
    assert compile_statement(query.get_compiler("default"), extensions=True) is None


def test_f_reference_cannot_resolve_an_application_transform(tables):
    class Rewrite(models.Transform):
        lookup_name = "rewrite"
        as_sql = _unexpected

    relation = FilteredRelation("players", condition=Q(players__score__gt=F("rating__rewrite")))
    with register_lookup(tables.team._meta.get_field("rating"), Rewrite):
        query = tables.team.objects.alias(chosen=relation).order_by("chosen__pk").query
        assert compile_statement(query.get_compiler("default")) is None
        assert compile_statement(query.get_compiler("default"), extensions=True) is None


def test_relation_lookup_cannot_invoke_a_replaced_reverse_hook(tables, monkeypatch):
    relation = FilteredRelation("players", condition=Q(players__isnull=False))
    rows = tables.team.objects.alias(chosen=relation).select_related("chosen")
    _compare(rows)
    monkeypatch.setattr(tables.team._meta.get_field("players"), "get_lookup", _unexpected)
    assert compile_statement(rows.query.get_compiler("default")) is None
    assert compile_statement(rows.query.get_compiler("default"), extensions=True) is None
