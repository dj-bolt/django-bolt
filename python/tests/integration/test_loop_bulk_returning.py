"""Compare short PostgreSQL RETURNING results with the installed Django."""

from __future__ import annotations

import pytest
from django.db import connections

from django_bolt import BoltAPI
from django_bolt.testing import TestClient
from tests.test_models import Tag

from . import test_async_orm_on_loop_postgres as pg
from . import test_loop_writes as loop_writes

on_loop = pg.on_loop
writes = loop_writes.bulk_writes
pytestmark = pytest.mark.postgres


def _objects(case):
    explicit = case.startswith("explicit")
    first = Tag(pk=500 if explicit else None, name="skip")
    if case.endswith("one"):
        return [first]
    second = Tag(pk=501 if explicit else None, name="skip-again" if case.endswith("all") else "returning")
    if case == "mixed":
        return [first, second, Tag(pk=502, name="separate")]
    return [first, second]


@pytest.mark.parametrize(
    "case",
    ["explicit", "explicit-all", "explicit-one", "auto", "auto-all", "auto-one", "mixed", "batched", "upsert"],
)
def test_trigger_suppresses_insert(writes, case):
    # The sequence counts attempts even when the transaction rolls back.
    # Use a fixed returned key to compare the same objects in both passes.
    with connections[pg.ALIAS].cursor() as cursor:
        cursor.execute("CREATE SEQUENCE attempts")
        cursor.execute("CREATE TABLE logged_tags (name text)")
        cursor.execute("""
            CREATE FUNCTION skip_tag() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                PERFORM nextval('attempts');
                INSERT INTO logged_tags VALUES (NEW.name);
                IF NEW.name LIKE 'skip%' THEN RETURN NULL; END IF;
                IF NEW.name = 'returning' THEN NEW.id = 600; END IF;
                RETURN NEW;
            END $$
        """)
        cursor.execute(f"""
            CREATE TRIGGER skip_tag BEFORE INSERT ON {Tag._meta.db_table}
            FOR EACH ROW EXECUTE FUNCTION skip_tag()
        """)
    tags = Tag.objects.using(pg.ALIAS)
    created = tags.filter(name__in=["returning", "separate"])
    options = {}
    if case == "upsert":
        options = {"update_conflicts": True, "update_fields": ["description"], "unique_fields": ["name"]}
    elif case == "batched":
        options = {"batch_size": 1}

    def outcome(items, error):
        state = [(obj.pk, obj._state.adding, obj._state.db) for obj in items]
        with connections[pg.ALIAS].cursor() as cursor:
            cursor.execute("SELECT name FROM logged_tags ORDER BY name")
            return error, state, list(created.order_by("pk").values_list("pk", "name")), cursor.fetchall()

    reference = _objects(case)
    error = ""
    try:
        tags.bulk_create(reference, **options)
    except (AssertionError, TypeError) as exc:
        error = type(exc).__name__
    expected = outcome(reference, error)
    created.delete()
    with connections[pg.ALIAS].cursor() as cursor:
        cursor.execute("DELETE FROM logged_tags")
    items = _objects(case)
    api = BoltAPI()

    @api.get("/bulk")
    async def bulk():
        try:
            await tags.abulk_create(items, **options)
        except (AssertionError, TypeError) as exc:
            return {"error": type(exc).__name__}
        return {"error": ""}

    with TestClient(api) as client:
        response = client.get("/bulk")
        assert response.status_code == 200, response.text
    assert outcome(items, response.json()["error"]) == expected
    assert len(writes) == (2 if case in ("batched", "mixed") else 1)
    with connections[pg.ALIAS].cursor() as cursor:
        cursor.execute("SELECT last_value FROM attempts")
        assert cursor.fetchone() == (2 * len(items),)
