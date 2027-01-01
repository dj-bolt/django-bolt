"""Local SQL rendering never authorizes synchronous database I/O on a running loop."""

from __future__ import annotations

import asyncio
import threading

import pytest
from django.core.exceptions import SynchronousOnlyOperation
from django.db import connections

from django_bolt import concurrency

from . import test_async_orm_on_loop_postgres as pg
from . import test_loop_interception as interception
from .test_loop_native import django_calls

on_loop = pg.on_loop
statements = interception.statements


@pytest.mark.postgres
def test_async_safety_rejects_sync_reads_after_local_compilation(on_loop, statements, monkeypatch):
    monkeypatch.delenv("DJANGO_ALLOW_ASYNC_UNSAFE", raising=False)
    concurrency.check_pool_environment()

    async def read():
        posts = pg._posts().filter(published=True)
        assert connections[pg.ALIAS].connection is None
        with (
            interception.trace_compilation() as compiled,
            django_calls() as calls,
            pytest.raises(SynchronousOnlyOperation, match="async context"),
        ):
            list(posts)
        assert compiled == [("SQLCompiler", threading.get_ident())]
        assert not calls["SQLCompiler.as_sql"]
        assert not statements
        assert connections[pg.ALIAS].connection is None
        assert posts._result_cache is None

    asyncio.run(read())
