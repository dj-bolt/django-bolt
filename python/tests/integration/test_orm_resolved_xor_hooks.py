"""XOR on volatile SQL, worker lookups and nullable scalar predicates."""

from __future__ import annotations

from threading import get_ident

import pytest
from django.db import connections
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models import F, Lookup, Q
from django.db.models.functions import Random

from django_bolt import BoltAPI, _orm_native
from django_bolt._orm_resolved import compile_statement
from tests.test_models import Author
from tests.test_orm_differential import Item

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_multivalued import compare_with_django
from .test_loop_native import check

on_loop = pg.on_loop
loop_selects = pg.loop_selects
pytestmark = pytest.mark.postgres


def test_random_xor_consumes_the_same_seeded_draws_as_django(postgres_database, monkeypatch):
    import psycopg  # noqa: PLC0415

    monkeypatch.setattr(_orm_native, "enabled", True)
    postgres = DatabaseWrapper({"OPTIONS": {}})
    query = (
        Item.objects.alias(chance=Random())
        .filter(Q(chance__lt=0.5) ^ Q(pk__lt=0))
        .order_by("uid")
        .values_list("uid")
        .query
    )
    rows = 'WITH "orm_differential_item" ("item key") AS (SELECT generate_series(1, 64)) '
    with psycopg.connect(**postgres_database) as conn:

        def read(statement):
            sql, params = statement
            conn.execute("SELECT setseed(0.125)")
            return conn.execute(rows + sql, params).fetchall()

        expected = read(query.clone().get_compiler(connection=postgres).as_sql())
        assert 0 < len(expected) < 64
        assert read(compile_statement(query.get_compiler(connection=postgres))) == expected


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_worker_xor_binds_each_lookup_result_once_per_phase(on_loop, loop_selects):
    api = BoltAPI()
    calls = []

    class FirstPass(Lookup):
        lookup_name = "first_pass"

        def as_sql(self, compiler, connection):
            calls.append(get_ident())
            return "%s = 1", (len(calls),)

    @api.get("/read")
    async def read():
        lookup = FirstPass(F("name"), "test")
        authors = Author.objects.using(pg.ALIAS).filter(Q(lookup) ^ Q(pk__lt=0))
        # Every row passes the first OR. The CASE condition is false on
        # its second rendering, so no row satisfies the sum.
        assert [name async for name in authors.values_list("name", flat=True)] == []
        assert len(calls) == 2
        assert calls[0] == calls[1] != get_ident()
        assert len(loop_selects) == 1
        return {"ok": True}

    check(api)


def test_pending_xor_with_leading_constants_nullable_rows_and_negation(on_loop):
    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Item)
    for rank, (size, live) in enumerate(((None, None), (None, False), (2, None), (2, True), (3, False))):
        Item.objects.using(pg.ALIAS).create(rank=rank, size=size, live=live, total=1, weight=0.5)

    def queries():
        items = Item.objects.using(pg.ALIAS).order_by("rank")
        empty = Q(pk__in=[])
        small = Q(size=2)
        active = Q(live=True)
        cases = {
            "empty first": empty ^ active,
            "full first": ~empty ^ active,
            "only empty": empty ^ empty,
            "only full": ~empty ^ ~empty,
            "full negated": ~(~empty ^ small),
            "empty negated": ~(empty ^ small),
            "negated mixed constants": ~(empty ^ active ^ ~empty ^ small),
            "full and nullable comparisons": ~empty ^ active ^ small,
            "negated nullable operands": ~(~empty ^ ~active ^ ~small),
            "nullable membership": ~(~empty ^ Q(size__in=[None, 2]) ^ active),
            "nested nullable": ~(((~empty ^ small) | active) ^ (empty ^ ~active)),
        }
        return {name: items.filter(predicate).values_list("rank", flat=True) for name, predicate in cases.items()}

    compare_with_django(queries)
