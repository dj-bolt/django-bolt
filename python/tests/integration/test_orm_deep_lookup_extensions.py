"""Application lookups inside deep Boolean groups use the real query's aliases."""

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
from django.core.exceptions import FullResultSet
from django.db import connections, models
from django.db.models import Exists, F, OuterRef, Q


@pytest.mark.postgres
def test_deep_lookup_extensions(postgres_database):
    import django_bolt  # noqa: PLC0415

    env = os.environ.copy()
    root = str(Path(django_bolt.__file__).resolve().parent.parent)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (root, env.get("PYTHONPATH"))))
    env.pop("DJANGO_SETTINGS_MODULE", None)
    result = subprocess.run(
        [sys.executable, __file__],
        env=env,
        input=json.dumps(postgres_database),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr


if __name__ == "__main__":
    params = json.load(sys.stdin)
    settings.configure(
        SECRET_KEY="lookup-test",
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
    django.setup()
    from django_bolt import _orm_native
    from django_bolt._orm_resolved import compile_statement

    _orm_native.enabled = True
    database = connections["default"]
    calls = []

    class Entry(models.Model):
        label = models.TextField()
        parent = models.ForeignKey("self", on_delete=models.CASCADE, null=True)

        class Meta:
            app_label = "deep_lookup"

    class Match(models.Lookup):
        lookup_name = "match"

        def as_postgresql(self, compiler, connection):
            assert connection is database
            assert compiler.where is compiler.query.where
            name = self.rhs.value if isinstance(self.rhs, models.Value) else self.rhs
            calls.append((compiler.query.subquery, name))
            if name == "all":
                raise FullResultSet
            column, args = self.process_lhs(compiler, connection)
            return f"{column} = %s", (*args, name)

    with database.schema_editor() as editor:
        editor.create_model(Entry)

    parent = Entry.objects.create(label="parent")
    Entry.objects.create(label="child", parent=parent)
    Entry.objects.create(label="other")

    def matches(name):
        return Q(Match(F("parent__label"), name))

    condition = (matches("all") | matches("unreachable")) & matches("parent")
    for n in range(48):
        condition = (condition | Q(pk__lt=-n)) & Q(pk__gte=-n)
    selected = Entry.objects.filter(condition)
    owners = Entry.objects.filter(Exists(selected.filter(parent=OuterRef("pk"))))

    async def on_loop(compiler):
        assert compile_statement(compiler, extensions=True) is None

    for rows, label, nested in ((selected, "child", False), (owners, "parent", True)):
        query = rows.values_list("label").query
        expected = query.clone().get_compiler(using="default").as_sql()
        assert calls == [(nested, "all"), (nested, "parent")]
        calls.clear()
        compiler = query.get_compiler(using="default")
        asyncio.run(on_loop(compiler))
        assert calls == []
        actual = compile_statement(compiler, extensions=True)
        assert actual == expected
        assert calls == [(nested, "all"), (nested, "parent")]
        calls.clear()
        with database.cursor() as cursor:
            cursor.execute(*actual)
            assert cursor.fetchall() == [(label,)]
    database.close()
