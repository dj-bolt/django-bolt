"""Native PostgreSQL window filters match Django's derived-table contract."""

from __future__ import annotations

import django
import pytest
from django.db import NotSupportedError
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.backends.postgresql.compiler import SQLCompiler
from django.db.models import (
    Avg,
    Case,
    Count,
    F,
    Max,
    Q,
    RowRange,
    Value,
    ValueRange,
    When,
    Window,
    WindowFrameExclusion,
)
from django.db.models.functions import Length, Rank, Upper
from django.db.models.lookups import Exact
from django.db.models.query import get_related_populators

from django_bolt import _orm_native
from django_bolt._orm_resolved import compile_statement
from tests.test_models import BlogPost


@pytest.fixture
def postgres(monkeypatch):
    monkeypatch.setattr(_orm_native, "enabled", True)
    return DatabaseWrapper({"OPTIONS": {}})


def hydrated_layout(compiler):
    info = compiler.klass_info
    if not info or not info.get("related_klass_infos"):
        return info
    # Compare the cached object populated from the row. The remote setter
    # for a many-to-one relation is a fresh callable on each compilation.
    post = info["model"]()
    mode = (BlogPost.objects.all()._fetch_mode,) if django.VERSION >= (6, 1) else ()
    for populator in get_related_populators(info, compiler.select, "default", *mode):
        populator.populate(tuple(range(compiler.col_count)), post)
    author = post._state.fields_cache["author"]
    return info["model"], info["select_fields"], author.pk, author.name, author.email, author._state.db


def assert_compiles(qs, postgres):
    query = qs.query
    selected = query.selected.copy() if query.selected is not None else None
    annotations = tuple(query.annotations)
    # Django's nested query adds temporary columns to a shared selection.
    # Keep the reference compiler independent of the native input.
    original = query.clone()
    if selected is not None:
        original.selected = selected.copy()
    stock = original.get_compiler(connection=postgres)
    expected = stock.as_sql()
    assert '"qualify"' in expected[0]
    for _ in range(2):
        compiler = query.get_compiler(connection=postgres)
        actual = compile_statement(compiler)
        assert actual == expected
        assert [type(p) for p in actual[1]] == [type(p) for p in expected[1]]
        assert compiler.col_count == stock.col_count
        assert compiler.annotation_col_map == stock.annotation_col_map
        assert compiler.has_extra_select == stock.has_extra_select
        assert hydrated_layout(compiler) == hydrated_layout(stock)
        assert query.selected == selected
        assert tuple(query.annotations) == annotations
    assert postgres.connection is None


def rank():
    return Window(Rank(), partition_by="published", order_by="-pk")


def ranked():
    return BlogPost.objects.annotate(
        position=rank(),
        difference=Window(Avg("pk"), partition_by="published") - F("pk"),
    ).order_by("published", "title")


@pytest.mark.parametrize(
    "condition",
    [
        Q(position=1),
        ~Q(position__gt=1),
        Q(position=1, difference__gt=0),
        Q(position=1) | Q(difference__gt=0),
        ~Q(position__gt=1, difference__lte=0),
        Q(position=1, title__startswith="A"),
        Q(position=1) | Q(title__in=["Ada", "Bob"]),
    ],
)
def test_qualify_filter_predicates(postgres, condition):
    assert_compiles(ranked().filter(condition), postgres)


@pytest.mark.parametrize(
    "build",
    [
        lambda: ranked().filter(position=1).values("title")[1:4],
        lambda: ranked().filter(position=1).values_list(Upper("title"), flat=True),
        lambda: ranked().filter(position=1).order_by("-position", "title"),
        lambda: ranked().filter(position=1).order_by(Length("title").desc()),
        lambda: ranked().filter(position=1).values("title").order_by("title"),
        lambda: BlogPost.objects.alias(position=rank()).filter(position=1).select_related("author"),
        lambda: BlogPost.objects.filter(Exact(rank(), 1)).order_by("title").values("title"),
        lambda: (
            BlogPost.objects.annotate(high=Window(Max("pk"), partition_by="published"))
            .filter(high=F("pk"))
            .values("title")
        ),
        lambda: (
            ranked().annotate(first=Case(When(position=1, then=True), default=False)).filter(first=True).values("title")
        ),
        lambda: ranked().annotate(first=Q(position=1)).filter(first=True).values("title"),
    ],
    ids=["sliced", "upper", "rank", "length", "position", "related", "lookup", "rhs", "case", "condition"],
)
def test_qualify_visible_and_masked_columns(postgres, build):
    assert_compiles(build(), postgres)


@pytest.mark.parametrize("condition", [Q(position=1, n__gte=1), Q(position=1) | Q(n__gte=1)])
def test_qualify_with_grouping_and_having(postgres, condition):
    qs = ranked().values("title").annotate(n=Count("tags")).filter(condition)
    assert_compiles(qs, postgres)


def test_custom_qualify_hook_keeps_django_in_control(postgres, monkeypatch):
    compiler = ranked().filter(position=1).query.get_compiler(connection=postgres)
    monkeypatch.setattr(SQLCompiler, "get_qualify_sql", lambda *_: pytest.fail("custom SQL hook"))
    assert compile_statement(compiler) is None


@pytest.mark.parametrize(
    "frame",
    [
        RowRange(start=2, end=1),
        RowRange(start="a"),
        RowRange(end="a"),
        ValueRange(start=1),
        ValueRange(end=-1),
        ValueRange(start="a"),
        ValueRange(end="a"),
        ValueRange(start=-1),
        ValueRange(end=1),
    ],
)
def test_window_frame_preserves_backend_validation(postgres, frame):
    query = BlogPost.objects.annotate(position=Window(Rank(), order_by="pk", frame=frame)).query
    with pytest.raises((ValueError, NotSupportedError)) as expected:
        query.clone().get_compiler(connection=postgres).as_sql()
    with pytest.raises(type(expected.value)) as actual:
        compile_statement(query.get_compiler(connection=postgres))
    assert str(actual.value) == str(expected.value)


@pytest.mark.parametrize("flag", ["supports_over_clause", "supports_frame_exclusion"])
def test_window_backend_feature_validation(postgres, monkeypatch, flag):
    frame = RowRange(start=-2, end=0, exclusion=WindowFrameExclusion.CURRENT_ROW)
    query = BlogPost.objects.annotate(position=Window(Rank(), order_by="pk", frame=frame)).query
    monkeypatch.setattr(postgres.features, flag, False)
    with pytest.raises(NotSupportedError) as expected:
        query.clone().get_compiler(connection=postgres).as_sql()
    with pytest.raises(NotSupportedError) as actual:
        compile_statement(query.get_compiler(connection=postgres))
    assert str(actual.value) == str(expected.value)


def test_custom_window_frame_backend_hook_declines_before_execution(postgres, monkeypatch):
    query = BlogPost.objects.annotate(position=Window(Rank(), order_by="pk", frame=RowRange())).query
    monkeypatch.setattr(postgres.ops, "window_frame_rows_start_end", lambda *_: pytest.fail("custom bounds hook"))
    assert compile_statement(query.get_compiler(connection=postgres)) is None


@pytest.mark.parametrize("term", [Value(2), Value(2).desc(), "?"], ids=["value", "wrapped-value", "random"])
def test_qualify_keeps_the_ordering_expression_in_the_inner_select(postgres, term):
    qs = ranked().filter(position=1).order_by(term).values("title")
    assert_compiles(qs, postgres)


@pytest.mark.parametrize("target", ["lookup", "window"])
@pytest.mark.parametrize("hook", ["get_source_expressions", "replace_expressions", "set_source_expressions"])
def test_qualify_replacement_hooks_run_only_under_django(postgres, monkeypatch, target, hook):
    query = ranked().filter(position__gt=1).query
    cls = Window if target == "window" else type(query.where.children[0])
    monkeypatch.setattr(cls, hook, lambda *_: pytest.fail("custom traversal hook"))
    assert compile_statement(query.get_compiler(connection=postgres)) is None
