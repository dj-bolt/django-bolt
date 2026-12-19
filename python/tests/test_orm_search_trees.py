"""Preserve Django's grouping and bind order on long PostgreSQL searches."""

from __future__ import annotations

import pytest
from django.contrib.postgres import search
from django.utils.safestring import SafeString

from django_bolt._orm_resolved import compile_statement

from . import test_orm_resolved_functions as functions
from .test_orm_differential import Item

postgres = functions.postgres
KINDS = ("query", "vector", "lexeme") if hasattr(search, "Lexeme") else ("query", "vector")
TERM_KINDS = tuple(kind for kind in KINDS if kind != "vector")


def search_rows(kind, count, *, reverse=False):
    def leaf(i):
        if kind == "vector":
            return search.SearchVector("label", config="simple", weight="ABCD"[i % 4])
        if kind == "query":
            term = search.SearchQuery(f"word{i}", config="english")
            return ~term if i % 2 else term
        return search.Lexeme(f" L'amour:(word{i}) ", prefix=bool(i % 2), weight="aBcD"[i % 4], invert=bool(i % 3))

    tree = leaf(0)
    for index in range(1, count):
        other = leaf(index)
        left, right = (other, tree) if reverse else (tree, other)
        if kind == "vector":
            tree = left + right
        elif index % 3:
            tree = left | right
        else:
            tree = left & right
    vector = tree if kind == "vector" else search.SearchVector("label", config="simple")
    term = search.SearchQuery("word") if kind == "vector" else tree
    if kind == "lexeme":
        term = search.SearchQuery(tree, config="simple", invert=True)
    return Item.objects.alias(words=vector).filter(words=term).values("rank").order_by()


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("reverse", [False, True])
def test_search_trees_preserve_parentheses_and_parameters(postgres, kind, reverse):
    functions.check(postgres, search_rows(kind, 96, reverse=reverse))


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("change", ["shared", "cycle", "connector"])
def test_reused_search_branches_and_invalid_trees(postgres, kind, change):
    rows = search_rows(kind, 4)
    # Reuse an already resolved expression, including Django's cached
    # aggregate/window flags. Only the branch under test changes.
    rows.query.get_compiler(connection=postgres).as_sql()
    predicate = rows.query.where.children[0]
    root = predicate.lhs if kind == "vector" else predicate.rhs
    if kind == "lexeme":
        root = root.source_expressions[-1]
    if change == "shared":
        root.rhs = root.lhs
        functions.check(postgres, rows)
        return
    if change == "cycle":
        root.rhs = root
    else:
        root.connector = "&&" if kind == "vector" else "OR"
    assert compile_statement(rows.query.get_compiler(connection=postgres)) is None


def terms_rows(kind, flag, weight=SafeString("b")):
    term = SafeString("it's a match")
    if kind == "lexeme":
        term = search.Lexeme(term, prefix=flag, invert=flag, weight=weight)
    query = search.SearchQuery(term, config="simple", invert=flag)
    return Item.objects.alias(words=search.SearchVector("label")).filter(words=query).values("rank").order_by()


@pytest.mark.parametrize("kind", TERM_KINDS)
@pytest.mark.parametrize(
    "flag",
    [None, True, 0, 2**90, -0.0, float("nan"), pytest.param("", id="empty-string"), pytest.param("0", id="text-zero")],
)
def test_search_flags_preserve_django_truthiness(postgres, kind, flag):
    functions.check(postgres, terms_rows(kind, flag))


@pytest.mark.parametrize("kind", TERM_KINDS)
def test_search_flag_hooks_stay_in_django(postgres, kind):
    class CustomFlag(int):
        def __bool__(self):
            raise TypeError("application flag")

    class CustomWeight(SafeString):
        def __bool__(self):
            raise TypeError("application weight")

    rows = terms_rows(kind, CustomFlag(0)) if kind == "query" else terms_rows(kind, False, CustomWeight("a"))
    assert compile_statement(rows.query.clone().get_compiler(connection=postgres)) is None
    with pytest.raises(TypeError, match="application flag" if kind == "query" else "application weight"):
        rows.query.clone().get_compiler(connection=postgres).as_sql()
