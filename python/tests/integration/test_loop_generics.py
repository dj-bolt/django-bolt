"""Generic relations use Django's content type cache and the worker's SELECTs."""

from __future__ import annotations

import pytest
from django.contrib.contenttypes.models import ContentType
from django.contrib.contenttypes.prefetch import GenericPrefetch
from django.db import connections
from django.test import override_settings

from django_bolt import BoltAPI
from django_bolt.testing import TestClient
from tests.test_models import Author, Note, Notebook

from . import test_async_orm_on_loop_postgres as pg

loop_selects = pg.loop_selects
on_loop = pg.on_loop

pytestmark = pytest.mark.postgres


class _Router:
    def db_for_read(self, model, **hints):
        # GenericForeignKey uses the unbound target model's base manager.
        return pg.ALIAS


@pytest.fixture
def notes(on_loop, monkeypatch):
    with connections[pg.ALIAS].schema_editor() as editor:
        for model in (ContentType, Notebook, Note):
            editor.create_model(model)
    monkeypatch.setattr(ContentType.objects, "_cache", {})
    books = Notebook.objects.using(pg.ALIAS)
    book = books.create(title="Alpha")
    books.create(title="Beta")
    types = ContentType.objects.db_manager(pg.ALIAS)
    notebook = types.get_for_model(Notebook)
    author = types.get_for_model(Author)
    Note.objects.using(pg.ALIAS).bulk_create(
        [
            Note(content_type_id=notebook.pk, object_id=book.pk, text="first"),
            Note(content_type_id=author.pk, object_id=book.pk, text="author"),
            Note(content_type_id=notebook.pk, object_id=book.pk, text="second"),
            Note(content_type_id=notebook.pk, object_id=999, text="deleted"),
        ]
    )
    with override_settings(DATABASE_ROUTERS=[_Router()]):
        yield


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_generic_prefetch_reuses_each_target_and_loads_cold_content_types(notes, loop_selects):
    api = BoltAPI()
    ContentType.objects.clear_cache()

    @api.get("/notes")
    async def read():
        qs = Note.objects.order_by("pk")
        targets = [note.content_object async for note in qs.prefetch_related("content_object")]
        assert targets[0] is targets[2]
        assert targets[0].title == "Alpha"
        assert targets[1].name == "Ada"
        assert targets[3] is None
        assert [alias for alias, _ in loop_selects] == [pg.ALIAS] * 5
        lookup = GenericPrefetch(
            "content_object",
            [Notebook.objects.prefetch_related("notes"), Author.objects.filter(name="Cy")],
            to_attr="target",
        )
        targets = [note.target async for note in qs.prefetch_related(lookup)]
        assert sorted(n.text for n in targets[0].notes.all()) == ["first", "second"]
        assert targets[1] is targets[3] is None
        assert len(loop_selects) == 9
        duplicate = GenericPrefetch("content_object", [Notebook.objects.all(), Notebook.objects.all()])
        with pytest.raises(ValueError, match="Only one queryset is allowed for each content type"):
            await qs.prefetch_related(duplicate).afirst()
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/notes").json() == {"ok": True}


def test_reverse_generic_prefetch_with_a_cold_content_type(notes, loop_selects):
    api = BoltAPI()
    ContentType.objects.clear_cache()

    @api.get("/books")
    async def read():
        books = Notebook.objects.order_by("pk").prefetch_related("notes")
        result = [sorted(n.text for n in b.notes.all()) async for b in books]
        assert [alias for alias, _ in loop_selects] == [pg.ALIAS] * 3
        return {"notes": result}

    with TestClient(api) as client:
        assert client.get("/books").json() == {"notes": [["first", "second"], []]}
