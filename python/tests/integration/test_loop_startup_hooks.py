"""Load application hooks before Django installs the PostgreSQL loop adapters."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import django
import pytest
from django.conf import settings
from django.db import connections, models


@pytest.mark.postgres
@pytest.mark.parametrize("mode", ["get", "update", "bulk_update", "async"])
def test_preinstalled_orm_hooks(postgres_database, mode):
    import django_bolt  # noqa: PLC0415

    # A fresh interpreter preserves the installation order of a Django app.
    env = os.environ.copy()
    root = str(Path(django_bolt.__file__).resolve().parent.parent)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (root, env.get("PYTHONPATH"))))
    env.pop("DJANGO_SETTINGS_MODULE", None)
    result = subprocess.run(
        [sys.executable, __file__, mode],
        env=env,
        input=json.dumps(postgres_database),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr


if __name__ == "__main__":
    mode = sys.argv[1]
    params = json.load(sys.stdin)
    settings.configure(
        SECRET_KEY="startup-test",
        INSTALLED_APPS=["django_bolt.orm"],
        BOLT_ASYNC_ORM_WRITES_ON_LOOP=True,
        DATABASES={
            "default": {
                "ENGINE": "django.db.backends.postgresql",
                "NAME": params.pop("dbname"),
                "USER": params.pop("user", ""),
                "PASSWORD": params.pop("password", ""),
                "HOST": params.pop("host", ""),
                "PORT": params.pop("port", ""),
                "OPTIONS": params,
            }
        },
    )

    def restrict(qs, *args, **kwargs):
        return original(qs.filter(pk=1), *args, **kwargs)

    async def blocked(*args, **kwargs):
        return "blocked"

    if mode == "async":
        models.QuerySet.aget = blocked
        models.QuerySet.acount = blocked
        models.QuerySet.aupdate = blocked
        models.QuerySet.abulk_update = blocked
        models.QuerySet.adelete = blocked
        models.QuerySet.acreate = blocked
        models.QuerySet.aget_or_create = blocked
        models.Model.asave = blocked
    else:
        original = getattr(models.QuerySet, mode)
        setattr(models.QuerySet, mode, restrict)
    django.setup()

    class Row(models.Model):
        count = models.IntegerField(default=0)

        class Meta:
            app_label = "startup"

    with connections["default"].schema_editor() as editor:
        editor.create_model(Row)
    rows = Row.objects.all()
    items = rows.bulk_create([Row(pk=1), Row(pk=2)])

    async def exercise():
        if mode == "async":
            assert await rows.aget(pk=1) == "blocked"
            assert await rows.acount() == "blocked"
            assert await rows.aupdate(count=1) == "blocked"
            assert await rows.abulk_update(items, ["count"]) == "blocked"
            assert await rows.adelete() == "blocked"
            assert await rows.acreate() == "blocked"
            assert await rows.aget_or_create(pk=1) == "blocked"
            assert await items[0].asave() == "blocked"
        elif mode == "get":
            assert (await rows.aget()).pk == 1
            with pytest.raises(Row.DoesNotExist):
                await rows.aget(pk=2)
        elif mode == "update":
            assert await rows.aupdate(count=4) == 1
        else:
            for row in items:
                row.count = 4
            assert await rows.abulk_update(items, ["count"]) == 1

    asyncio.run(exercise())
    assert list(rows.order_by("pk").values_list("count", flat=True)) == ([0, 0] if mode in ("async", "get") else [4, 0])
    connections.close_all()
