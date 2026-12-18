"""Exercise SQL execution and Django's related-row population together."""

from __future__ import annotations

import pytest
from django.db import connections

from django_bolt import BoltAPI

from ..test_orm_deep_related import ChainNode, path
from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check, django_calls

on_loop = pg.on_loop
loop_selects = pg.loop_selects
pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True}], indirect=True)
def test_deep_parent_chain_is_cached_in_one_query(on_loop, loop_selects):
    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(ChainNode)
    depth = 69
    rows = ChainNode.objects.using(pg.ALIAS)
    rows.bulk_create([ChainNode(pk=i, parent_id=i - 1 or None) for i in range(1, depth + 2)])
    chain = rows.select_related(path(depth))
    api = BoltAPI()

    @api.get("/read")
    async def read():
        with django_calls(ChainNode) as calls:
            node = await chain.aget(pk=depth + 1)
        assert not calls["SQLCompiler.as_sql"]
        for pk in range(depth + 1, 1, -1):
            assert node.pk == pk
            assert "parent" in node._state.fields_cache
            node = node.parent
        assert node.pk == 1 and node.parent_id is None
        assert [alias for alias, _ in loop_selects] == [pg.ALIAS]
        return {"ok": True}

    check(api)
