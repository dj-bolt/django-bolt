"""An upsert must observe the same application evaluation hooks as QuerySet.get()."""

from __future__ import annotations

from threading import get_ident

import pytest
from django.db.backends.signals import connection_created
from django.db.models import QuerySet
from django.db.models.query import ModelIterable

from django_bolt import BoltAPI
from tests.test_models import BlogPost, Tag

from . import test_async_orm_on_loop_postgres as pg
from . import test_loop_upsert
from .test_loop_native import check

on_loop = pg.on_loop
statements = test_loop_upsert.statements
pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("related", [False, True])
@pytest.mark.parametrize("method", ["get_or_create", "update_or_create"])
@pytest.mark.parametrize(
    ("cls", "hook", "late"),
    [
        (QuerySet, "__len__", False),
        (QuerySet, "_fetch_all", False),
        (ModelIterable, "__iter__", False),
        (ModelIterable, "__init__", False),
        (QuerySet, "__len__", True),
    ],
)
def test_upsert_preserves_lookup_hooks(statements, monkeypatch, related, method, cls, hook, late):
    api = BoltAPI()
    tags = Tag.objects.using(pg.ALIAS)
    source = BlogPost.objects.using(pg.ALIAS).get(title="Lanes").tags if related else tags
    params = {"name": "rust", "defaults": {"description": "forbidden"}}
    calls = []
    original = getattr(cls, hook)

    def reject(self, *args, **kwargs):
        qs = self if cls is QuerySet else (args[0] if hook == "__init__" else self.queryset)
        if qs.model is Tag:
            calls.append(get_ident())
            raise PermissionError("blocked lookup")
        return original(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(cls, hook, reject)
        with pytest.raises(PermissionError, match="blocked lookup"):
            getattr(source, method)(**params)
    calls.clear()

    @api.get("/read")
    async def read():
        with monkeypatch.context() as patch:

            def install(connection, **kwargs):
                if connection.alias == pg.ALIAS:
                    patch.setattr(cls, hook, reject)

            if late:
                connection_created.connect(install)
            else:
                patch.setattr(cls, hook, reject)
            try:
                with pytest.raises(PermissionError, match="blocked lookup"):
                    await getattr(source, f"a{method}")(**params)
            finally:
                connection_created.disconnect(install)
        assert len(calls) == 1 and calls[0] != get_ident()
        return {"ok": True}

    check(api)
    assert tags.get(name="rust").description != "forbidden"
