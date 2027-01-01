"""A cached authentication query keeps the routed alias and Django converters."""

from __future__ import annotations

import pytest
from django.db import connections, models
from django.test import override_settings

from django_bolt import BoltAPI
from django_bolt.auth import JWTAuthentication
from django_bolt.auth.pk_loader import _pk_query_cache

from . import test_async_orm_on_loop_postgres as pg
from .test_loop_native import check, django_calls

pytestmark = pytest.mark.postgres
on_loop = pg.on_loop


class Account(models.Model):
    claims = models.JSONField()
    is_active = models.BooleanField(default=True)

    class Meta:
        app_label = "loop_auth_pk"


class AccountAuthentication(JWTAuthentication):
    _user_model = Account


class AccountRouter:
    def db_for_read(self, model, **hints):
        return pg.ALIAS if model is Account else None


def test_cached_user_load_binds_each_subject_and_decodes_claims(on_loop):
    with connections[pg.ALIAS].schema_editor() as editor:
        editor.create_model(Account)
    accounts = Account.objects.using(pg.ALIAS)
    first = accounts.create(claims={"scope": ["read", "write"]})
    second = accounts.create(claims={"scope": [], "verified": True})
    inactive = accounts.create(claims={}, is_active=False)
    api = BoltAPI()
    auth = AccountAuthentication()

    @api.get("/read")
    async def read():
        with django_calls(Account) as calls:
            for saved in (first, second):
                loaded = await auth.get_user(str(saved.pk), {})
                assert loaded == saved
                assert loaded.claims == saved.claims
                assert loaded._state.db == pg.ALIAS
            assert await auth.get_user(str(inactive.pk), {}) is None
        assert not calls["SQLCompiler.as_sql"]
        return {"ok": True}

    try:
        with override_settings(DATABASE_ROUTERS=[AccountRouter()]):
            check(api)
    finally:
        _pk_query_cache.pop((Account, pg.ALIAS), None)
