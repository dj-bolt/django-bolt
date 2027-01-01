"""Exercise real PostgreSQL inet parameters with both psycopg binding modes."""

from __future__ import annotations

from ipaddress import ip_address

import pytest
from django.db import connections, models
from django.test import override_settings

from django_bolt import BoltAPI, async_orm

from ..test_orm_inet_flags import Endpoint, Permission
from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check

on_loop = pg.on_loop
loop_selects = pg.loop_selects
pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_ip_patterns_and_updates_use_typed_parameters(on_loop, loop_selects):
    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Endpoint)
    endpoints = Endpoint.objects.using(pg.ALIAS)
    full = Permission.READ | Permission.WRITE
    value = models.Value(full, output_field=models.IntegerField())
    api = BoltAPI()

    @api.get("/read")
    async def read():
        a, b = await endpoints.abulk_create(
            [
                Endpoint(address="::ffff:127.0.0.1", permissions=Permission.READ),
                Endpoint(address="2001:0db8::1", permissions=Permission.WRITE),
            ]
        )
        extra = await endpoints.acreate(address="10.0.0.1", permissions=value)
        assert await endpoints.filter(address="127.0.0.1").aupdate(permissions=value) == 1

        loop_selects.clear()
        for address, pk in (("127.0.0.1", a.pk), ("2001:db8::1", b.pk)):
            assert (await endpoints.aget(address=address)).pk == pk
            assert (await endpoints.aget(address__icontains=ip_address(address))).pk == pk
        rows = endpoints.filter(permissions=value).order_by("pk").values_list("pk", "permissions")
        assert [row async for row in rows] == [(a.pk, 3), (extra.pk, 3)]
        assert len(loop_selects) == 5
        return {"ok": True}

    try:
        with override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True):
            check(api)
    finally:
        async_orm.configure()
