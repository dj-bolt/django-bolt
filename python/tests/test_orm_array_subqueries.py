"""Array IN must honor the database of the outer PostgreSQL compiler."""

from __future__ import annotations

import pytest
from django.db import router

from django_bolt._orm_resolved import compile_statement

from . import test_orm_resolved_postgres as pg

postgres = pg.postgres
entries = pg.entries


@pytest.mark.parametrize("field", ["numbers", "grid", "metadata", "ages", "day", "pk"])
@pytest.mark.parametrize("alias", [None, "replica", "other"])
def test_subquery_database_uses_compiler_connection(postgres, entries, monkeypatch, field, alias):
    postgres.alias = "replica"
    inner = entries.using(alias).filter(score__gt=2).values(field)
    rows = entries.using(postgres.alias).filter(**{field + "__in": inner}).values("pk")

    def deny_routing(*args, **kwargs):
        raise AssertionError("Compiling an IN subquery must not consult the router")

    monkeypatch.setattr(router, "db_for_read", deny_routing)
    if alias == "other":
        with pytest.raises(ValueError, match="different databases") as stock:
            rows.query.clone().get_compiler(connection=postgres).as_sql()
        with pytest.raises(ValueError) as native:
            compile_statement(rows.query.clone().get_compiler(connection=postgres))
        assert native.value.args == stock.value.args
    else:
        pg.check(postgres, rows)
    assert postgres.connection is None


def test_array_subquery_does_not_invoke_custom_alias_comparisons(postgres, entries):
    class CustomAlias(str):
        def __eq__(self, other):
            raise AssertionError("An application alias cannot be compared on the loop")

        __hash__ = str.__hash__

    inner = entries.using(CustomAlias(postgres.alias)).values("numbers")
    rows = entries.filter(numbers__in=inner)
    assert compile_statement(rows.query.get_compiler(connection=postgres)) is None
    assert postgres.connection is None
