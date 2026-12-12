"""A QuerySet that a handler gets from a helper loads on the ORM pool.

The analysis of a handler finds the ORM calls in the handler itself. It cannot
see the ORM calls of a helper, so such a handler takes a fast path that does
not expect a QuerySet. Each fast path must still load the rows on the ORM
pool: not on the server worker thread, and not on the event loop, where Django
raises ``SynchronousOnlyOperation``.
"""

from __future__ import annotations

import asyncio

import msgspec
import pytest
from django.db.models.sql.query import Query

from django_bolt import BoltAPI
from django_bolt.middleware import middleware
from django_bolt.testing import TestClient

from .test_models import Article, Author, BlogPost, Tag
from .test_request_only_dispatch import ThreadRecordingQuerySet, articles


class Row(msgspec.Struct):
    title: str


async def passthrough(request, call_next):
    return await call_next(request)


def sync_typed(api: BoltAPI) -> None:
    @api.get("/articles")
    def listing(n: int = 0):
        return articles()


def async_typed(api: BoltAPI) -> None:
    @api.get("/articles")
    async def listing(n: int = 0):
        return articles()


def sync_no_params(api: BoltAPI) -> None:
    @api.get("/articles")
    def listing():
        return articles()


def async_no_params(api: BoltAPI) -> None:
    @api.get("/articles")
    async def listing():
        return articles()


def sync_typed_validated(api: BoltAPI) -> None:
    @api.get("/articles")
    def listing(n: int = 0) -> list[Row]:
        return articles()


def async_typed_validated(api: BoltAPI) -> None:
    @api.get("/articles")
    async def listing(n: int = 0) -> list[Row]:
        return articles()


def sync_typed_with_middleware(api: BoltAPI) -> None:
    @api.get("/articles")
    @middleware(passthrough)
    def listing(n: int = 0):
        return articles()


# With ``validate_response=False``, a ``list[...]`` annotation sends the result
# straight to the encoder. The encoder does not know a QuerySet.


def sync_typed_unvalidated(api: BoltAPI) -> None:
    @api.get("/articles", validate_response=False)
    def listing(n: int = 0) -> list[Row]:
        return articles()


def sync_no_params_unvalidated(api: BoltAPI) -> None:
    @api.get("/articles", validate_response=False)
    def listing() -> list[Row]:
        return articles()


def async_typed_unvalidated(api: BoltAPI) -> None:
    @api.get("/articles", validate_response=False)
    async def listing(n: int = 0) -> list[Row]:
        return articles()


def async_no_params_unvalidated(api: BoltAPI) -> None:
    @api.get("/articles", validate_response=False)
    async def listing() -> list[Row]:
        return articles()


def async_awaits_unvalidated(api: BoltAPI) -> None:
    @api.get("/articles", validate_response=False)
    async def listing(n: int = 0) -> list[Row]:
        await asyncio.sleep(0)
        return articles()


def async_awaits_no_params_unvalidated(api: BoltAPI) -> None:
    @api.get("/articles", validate_response=False)
    async def listing() -> list[Row]:
        await asyncio.sleep(0)
        return articles()


def sync_typed_unvalidated_with_middleware(api: BoltAPI) -> None:
    @api.get("/articles", validate_response=False)
    @middleware(passthrough)
    def listing(n: int = 0) -> list[Row]:
        return articles()


def sync_no_params_unvalidated_with_middleware(api: BoltAPI) -> None:
    @api.get("/articles", validate_response=False)
    @middleware(passthrough)
    def listing() -> list[Row]:
        return articles()


# A route with one response model for each status code has its own executor.


class Missing(msgspec.Struct):
    detail: str


PER_STATUS = {200: list[Row], 404: Missing}


def sync_per_status(api: BoltAPI) -> None:
    @api.get("/articles", response_model=PER_STATUS)
    def listing(n: int = 0):
        return articles()


def sync_per_status_tuple(api: BoltAPI) -> None:
    @api.get("/articles", response_model=PER_STATUS)
    def listing(n: int = 0):
        return 200, articles()


def sync_per_status_unvalidated_tuple(api: BoltAPI) -> None:
    @api.get("/articles", response_model=PER_STATUS, validate_response=False)
    def listing(n: int = 0):
        return 200, articles()


def async_per_status(api: BoltAPI) -> None:
    @api.get("/articles", response_model=PER_STATUS)
    async def listing(n: int = 0):
        return articles()


def async_per_status_tuple(api: BoltAPI) -> None:
    @api.get("/articles", response_model=PER_STATUS)
    async def listing(n: int = 0):
        await asyncio.sleep(0)
        return 200, articles()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "register",
    [
        sync_typed,
        async_typed,
        sync_no_params,
        async_no_params,
        sync_typed_validated,
        async_typed_validated,
        sync_typed_with_middleware,
        sync_typed_unvalidated,
        sync_no_params_unvalidated,
        async_typed_unvalidated,
        async_no_params_unvalidated,
        async_awaits_unvalidated,
        async_awaits_no_params_unvalidated,
        sync_typed_unvalidated_with_middleware,
        sync_no_params_unvalidated_with_middleware,
        sync_per_status,
        sync_per_status_tuple,
        sync_per_status_unvalidated_tuple,
        async_per_status,
        async_per_status_tuple,
    ],
)
def test_a_queryset_from_a_helper_loads_on_the_orm_pool(register):
    api = BoltAPI()
    register(api)
    Article.objects.create(title="One", content="First", author="A")
    ThreadRecordingQuerySet.threads.clear()
    with TestClient(api) as client:
        response = client.get("/articles")

    assert response.status_code == 200, response.text
    assert [row["title"] for row in response.json()] == ["One"]
    assert ThreadRecordingQuerySet.threads
    assert all(name.startswith("bolt_orm") for name in ThreadRecordingQuerySet.threads), ThreadRecordingQuerySet.threads


@pytest.mark.django_db(transaction=True)
def test_matching_values_projection_is_built_once_but_reads_fresh_rows(monkeypatch):
    Article.objects.create(title="One", content="First", author="A")
    projections = []
    set_values = Query.set_values

    def record(self, fields):
        projections.append(fields)
        return set_values(self, fields)

    monkeypatch.setattr(Query, "set_values", record)
    rows = Article.objects.values("title")
    assert list(rows) == [{"title": "One"}]
    Article.objects.update(title="Two")
    api = BoltAPI()

    @api.get("/articles")
    async def listing() -> list[Row]:
        return rows

    with TestClient(api) as client:
        response = client.get("/articles")
    assert response.json() == [{"title": "Two"}]
    assert projections == [("title",)]


class TagRow(msgspec.Struct):
    tags__name: str


@pytest.mark.django_db(transaction=True)
def test_filtered_relation_reselects_the_matching_join():
    author = Author.objects.create(name="Writer", email="writer@example.org")
    post = BlogPost.objects.create(title="One", author=author)
    post.tags.add(Tag.objects.create(name="A"), Tag.objects.create(name="B"))
    rows = BlogPost.objects.values("tags__name").filter(tags__name="A")
    api = BoltAPI()

    @api.get("/tags")
    async def listing() -> list[TagRow]:
        return rows

    with TestClient(api) as client:
        response = client.get("/tags")
    assert response.json() == list(rows.values("tags__name"))
