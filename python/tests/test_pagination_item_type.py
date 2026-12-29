"""A paginated route sends only the fields of the item type that it declares.

A page that ignores the declared type falls back to all the columns of the model.
With the User model, the page then has the password hashes.
"""

from __future__ import annotations

import builtins
import functools
import gc
import weakref
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Any, Generic, NamedTuple, NewType, TypedDict, TypeVar

import attrs
import msgspec
import pytest

from django_bolt import (
    JSON,
    BoltAPI,
    CursorPagination,
    LimitOffsetPagination,
    ModelViewSet,
    PageNumberPagination,
    PaginatedResponse,
    action,
    paginate,
)
from django_bolt.openapi import OpenAPIConfig
from django_bolt.serializers import Serializer
from django_bolt.testing import TestClient
from django_bolt.views import ViewSet

from .test_models import Article

if TYPE_CHECKING:
    from .test_models import User

T = TypeVar("T")


@dataclass
class ArticleDataclass:
    id: int
    title: str


@attrs.define
class ArticleAttrs:
    id: int
    title: str


class ArticleStruct(msgspec.Struct):
    id: int
    title: str


class ArticleSerializer(Serializer):
    id: int
    title: str


class StaffArticle(Serializer):
    id: int
    title: str
    content: str


class ArticleTypedDict(TypedDict):
    id: int
    title: str


class ArticleNamedTuple(NamedTuple):
    id: int
    title: str


class GenericStruct(msgspec.Struct, Generic[T]):  # noqa: UP046 — PEP 695 params are unresolvable under PEP 563
    id: int
    title: T


class GenericSerializer(Serializer, Generic[T]):  # noqa: UP046 — PEP 695 params are unresolvable under PEP 563
    id: int
    title: T


class WriteOnlyContent(Serializer, Generic[T]):  # noqa: UP046 — PEP 695 params are unresolvable under PEP 563
    class Config:
        write_only = {"content"}

    id: int
    title: T
    content: str


type ArticleAlias = ArticleSerializer
ArticleNewType = NewType("ArticleNewType", ArticleSerializer)


class Page(msgspec.Struct, Generic[T]):  # noqa: UP046 — PEP 695 params are unresolvable under PEP 563
    results: list[T]


class CustomEnvelopePagination(PageNumberPagination):
    response_class = Page

    def build_response(self, items, **info):
        return Page(results=items)


class IdCursorPagination(CursorPagination):
    ordering = "id"


@pytest.fixture
def article(db):
    return Article.objects.create(title="hello", content="secret", author="ana")


def _narrow(article):
    return [{"id": article.id, "title": "hello"}]


def _wide(article):
    return [{"id": article.id, "title": "hello", "content": "secret"}]


def _keep_metadata(handler):
    """A decorator of an application, between the route and @paginate."""

    @functools.wraps(handler)
    async def inner(*args, **kwargs):
        return await handler(*args, **kwargs)

    return inner


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("scheme", [PageNumberPagination, LimitOffsetPagination, IdCursorPagination])
@pytest.mark.parametrize(
    "response_model",
    [
        list[ArticleDataclass],
        list[ArticleAttrs],
        list[ArticleStruct],
        list[ArticleSerializer],
        list[GenericStruct[str]],
        list[GenericSerializer[str]],
        list[ArticleAlias],
        list[ArticleNewType],
        list[Annotated[ArticleSerializer, "row"]],
        list[Annotated[ArticleDataclass, "row"]],
        list[ArticleSerializer | None],
        list[ArticleDataclass | None],
        list[ArticleDataclass] | None,
        list[ArticleDataclass] | JSON,
        PaginatedResponse[ArticleDataclass],
        {200: list[ArticleDataclass]},
        {404: ArticleStruct, ...: list[ArticleDataclass]},
    ],
    ids=str,
)
def test_a_page_has_only_the_fields_of_the_declared_item_type(article, scheme, response_model):
    api = BoltAPI()

    @api.get("/articles", response_model=response_model)
    @paginate(scheme)
    async def list_articles(request):
        return Article.objects.order_by("id")

    with TestClient(api) as client:
        response = client.get("/articles")

    assert response.status_code == 200, response.text
    assert response.json()["items"] == _narrow(article)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("scheme", [PageNumberPagination, LimitOffsetPagination, IdCursorPagination])
@pytest.mark.parametrize(
    "item_type",
    [
        ArticleDataclass,
        ArticleAttrs,
        ArticleStruct,
        ArticleSerializer,
        GenericStruct[str],
        GenericSerializer[str],
        ArticleAlias,
        ArticleNewType,
        ArticleTypedDict,
        ArticleNamedTuple,
        Annotated[ArticleSerializer, "row"],
        ArticleDataclass | None,
        ArticleDataclass | dict,
        ArticleSerializer | ArticleStruct,
        list[ArticleDataclass],
        int,
    ],
    ids=str,
)
def test_a_page_answers_as_the_same_route_with_no_paginate(article, scheme, item_type):
    """The items are the same, or both routes refuse the rows. Thus a type with no special case cannot leak."""
    api = BoltAPI()

    async def list_articles(request):
        return Article.objects.order_by("id")

    api.get("/plain", response_model=list[item_type])(list_articles)
    api.get("/paged", response_model=list[item_type])(paginate(scheme)(list_articles))

    with TestClient(api, raise_server_exceptions=False) as client:
        plain = client.get("/plain")
        paged = client.get("/paged")

    assert "secret" not in paged.text
    assert paged.status_code == plain.status_code, paged.text
    if plain.status_code == 200:
        assert paged.json()["items"] == plain.json()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("validate_response", [True, False])
def test_a_paginated_function_that_is_not_the_route_uses_its_own_annotation(article, validate_response):
    """Another handler or an overriding method calls it. No route gives it an item type."""
    api = BoltAPI(validate_response=validate_response)

    @paginate(PageNumberPagination)
    async def list_articles(request, author: User | None = None) -> list[ArticleSerializer]:
        return Article.objects.order_by("id")

    @api.get("/articles")
    async def articles(request):
        return await list_articles(request)

    class PaginatedList(ViewSet):
        @paginate(PageNumberPagination)
        async def list(self, request) -> builtins.list[ArticleSerializer]:
            return Article.objects.order_by("id")

    @api.viewset("/set")
    class ArticleViewSet(PaginatedList):
        async def list(self, request):
            return await super().list(request)

    with TestClient(api) as client:
        for path in ("/articles", "/set"):
            assert client.get(path).json()["items"] == _narrow(article), path


@pytest.mark.django_db(transaction=True)
def test_a_paginated_function_that_is_not_the_route_can_name_the_custom_envelope(article):
    api = BoltAPI()

    @paginate(CustomEnvelopePagination)
    async def list_articles(request) -> Page[ArticleDataclass]:
        return Article.objects.order_by("id")

    @api.get("/articles")
    async def articles(request):
        return await list_articles(request)

    with TestClient(api) as client:
        assert client.get("/articles").json() == {"results": _narrow(article)}


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("validate_response", [True, False])
def test_an_override_that_calls_an_untyped_paginated_list_uses_the_serializer_of_the_view(article, validate_response):
    api = BoltAPI(validate_response=validate_response)

    class PaginatedList(ViewSet):
        @paginate(PageNumberPagination)
        async def list(self, request):
            return Article.objects.order_by("id")

    @api.viewset("/set")
    class ArticleViewSet(PaginatedList):
        serializer_class = ArticleSerializer

        async def list(self, request):
            return await super().list(request)

    with TestClient(api, raise_server_exceptions=False) as client:
        response = client.get("/set")

    # With validation, the override declares list[ArticleSerializer] and returns a page. That is a 500.
    assert "secret" not in response.text
    if not validate_response:
        assert response.json()["items"] == _narrow(article)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("validate_response", [True, False])
def test_an_override_that_calls_a_paginated_list_uses_its_response_model(article, validate_response):
    api = BoltAPI(validate_response=validate_response)

    class PaginatedList(ViewSet):
        @paginate(PageNumberPagination)
        async def list(self, request):
            return Article.objects.order_by("id")

    # In the class body, list is the method.
    PaginatedList.list.response_model = list[ArticleSerializer]

    @api.viewset("/set")
    class ArticleViewSet(PaginatedList):
        async def list(self, request):
            return await super().list(request)

    with TestClient(api) as client:
        assert client.get("/set").json()["items"] == _narrow(article)


@pytest.mark.django_db(transaction=True)
def test_response_model_none_removes_the_annotation(article):
    """As for a route with no @paginate, response_model takes precedence over the annotation."""
    api = BoltAPI()

    @api.get("/articles", response_model=None)
    @paginate(PageNumberPagination)
    async def list_articles(request) -> list[ArticleSerializer]:
        return Article.objects.order_by("id")

    with TestClient(api) as client:
        assert client.get("/articles").json()["items"][0]["author"] == "ana"


@pytest.mark.django_db(transaction=True)
def test_the_return_annotation_can_be_the_custom_envelope(article):
    api = BoltAPI()

    @api.get("/articles")
    @paginate(CustomEnvelopePagination)
    async def list_articles(request) -> Page[ArticleDataclass]:
        return Article.objects.order_by("id")

    with TestClient(api) as client:
        response = client.get("/articles")

    assert response.status_code == 200, response.text
    assert response.json() == {"results": _narrow(article)}


@pytest.mark.django_db(transaction=True)
def test_a_typed_dict_item_reads_a_values_row_and_refuses_a_model_instance(article):
    """The page answers as the same route with no @paginate."""
    api = BoltAPI()

    @api.get("/rows")
    @paginate(PageNumberPagination)
    async def rows(request) -> list[ArticleTypedDict]:
        return Article.objects.order_by("id").values()

    @api.get("/instances")
    @paginate(PageNumberPagination)
    async def instances(request) -> list[ArticleTypedDict]:
        return Article.objects.order_by("id")

    with TestClient(api, raise_server_exceptions=False) as client:
        rows_response = client.get("/rows")
        instances_response = client.get("/instances")

    assert rows_response.json()["items"] == _narrow(article)
    assert instances_response.status_code == 500
    assert "secret" not in instances_response.text


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "response_model",
    [None, Any, list, list[Any], list[dict], list[dict[str, Any]], list[Article]],
    ids=str,
)
def test_a_type_that_names_no_fields_gives_all_the_columns(article, response_model):
    """This is the documented page of a route with no item type. The model itself also names all its columns."""
    api = BoltAPI(validate_response=False)

    @api.get("/articles", response_model=response_model)
    @paginate(PageNumberPagination)
    async def list_articles(request):
        return Article.objects.order_by("id")

    with TestClient(api) as client:
        item = client.get("/articles").json()["items"][0]

    assert item["content"] == "secret"
    assert item["author"] == "ana"


@pytest.mark.parametrize(
    "response_model",
    [
        Sequence[ArticleDataclass],
        tuple[ArticleDataclass, ...],
        ArticleDataclass,
        ArticleStruct,
        ArticleAttrs,
        ArticleTypedDict,
        ArticleNamedTuple,
        Page[ArticleStruct],
    ],
    ids=str,
)
def test_a_declared_type_with_no_item_type_is_an_error_at_registration(response_model):
    """With validate_response=False, such a route sent all the columns."""
    api = BoltAPI(validate_response=False)

    @paginate(PageNumberPagination)
    async def list_articles(request):
        return Article.objects.order_by("id")

    with pytest.raises(TypeError, match=r"@paginate cannot read the item type .* Declare list\[Item\]"):
        api.get("/articles", response_model=response_model)(list_articles)


@pytest.mark.django_db(transaction=True)
def test_a_decorator_above_paginate_keeps_the_item_type(article):
    api = BoltAPI()

    @api.get("/articles")
    @_keep_metadata
    @paginate(PageNumberPagination)
    async def list_articles(request) -> list[ArticleSerializer]:
        return Article.objects.order_by("id")

    @api.viewset("/set")
    class ArticleViewSet(ViewSet):
        @_keep_metadata
        @paginate(PageNumberPagination)
        async def list(self, request) -> builtins.list[ArticleSerializer]:
            return Article.objects.order_by("id")

        @action(methods=["GET"], detail=False)
        @_keep_metadata
        @paginate(PageNumberPagination)
        async def recent(self, request) -> builtins.list[ArticleSerializer]:
            return Article.objects.order_by("id")

    with TestClient(api) as client:
        for path in ("/articles", "/set", "/set/recent"):
            assert client.get(path).json()["items"] == _narrow(article), path


@pytest.mark.django_db(transaction=True)
def test_the_pagination_class_can_set_the_serializer(article):
    class ArticlePages(PageNumberPagination):
        serializer_class = ArticleSerializer

    api = BoltAPI()

    @api.get("/articles")
    @paginate(ArticlePages)
    async def list_articles(request):
        return Article.objects.order_by("id")

    with TestClient(api) as client:
        assert client.get("/articles").json()["items"] == _narrow(article)


def test_one_paginated_function_with_two_item_types_is_an_error():
    """The function holds one item type. The route with the narrow type would send the fields of the other."""
    api = BoltAPI()

    @paginate(PageNumberPagination)
    async def list_articles(request):
        return Article.objects.order_by("id")

    api.get("/public", response_model=list[ArticleSerializer])(list_articles)
    api.get("/public-too", response_model=list[ArticleSerializer])(list_articles)
    with pytest.raises(TypeError, match="ArticleSerializer.*StaffArticle"):
        api.get("/staff", response_model=list[StaffArticle])(list_articles)


# ============================================================================
# ViewSets
# ============================================================================


class RequestSerializerMixin:
    def get_serializer_class(self, action=None):
        return StaffArticle if self.request.headers.get("x-staff") else ArticleSerializer


@pytest.mark.django_db(transaction=True)
def test_get_serializer_class_can_choose_the_item_type_from_the_request(article):
    api = BoltAPI()

    @api.viewset("/class")
    class PaginationClass(RequestSerializerMixin, ModelViewSet):
        queryset = Article.objects.order_by("id")
        pagination_class = PageNumberPagination

    @api.viewset("/decorator")
    class PaginateDecorator(RequestSerializerMixin, ViewSet):
        serializer_class = ArticleSerializer

        @paginate(PageNumberPagination)
        async def list(self, request):
            return Article.objects.order_by("id")

    with TestClient(api) as client:
        for path in ("/class", "/decorator"):
            # In turn, so that a page does not keep the serializer of the request before.
            for _ in range(2):
                assert client.get(path).json()["items"] == _narrow(article), path
                assert client.get(path, headers={"x-staff": "1"}).json()["items"] == _wide(article), path


def _assert_page_schema(schema, response, item_name):
    page = response["content"]["application/json"]["schema"]["$ref"].split("/")[-1]
    items = schema["components"]["schemas"][page]["properties"]["items"]
    assert items["items"]["$ref"] == f"#/components/schemas/{item_name}"


@pytest.mark.django_db(transaction=True)
def test_get_serializer_class_with_no_action_parameter(article):
    """Django REST framework calls the method with no argument."""
    api = BoltAPI(openapi_config=OpenAPIConfig(title="Articles", version="1"))

    @api.viewset("/articles")
    class ArticleViewSet(ModelViewSet):
        queryset = Article.objects.order_by("id")
        pagination_class = PageNumberPagination

        def get_serializer_class(self):
            return ArticleSerializer if self.action == "list" else StaffArticle

    api._register_openapi_routes()
    with TestClient(api) as client:
        assert client.get("/articles").json()["items"] == _narrow(article)
        schema = client.get("/docs/openapi.json").json()
    response = schema["paths"]["/articles"]["get"]["responses"]["200"]
    _assert_page_schema(schema, response, "ArticleSerializer")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("paginated", [True, False])
def test_dictionary_metadata_on_an_item(article, paginated):
    api = BoltAPI(openapi_config=OpenAPIConfig(title="Articles", version="1"))

    async def articles(request) -> list[Annotated[ArticleStruct, {"label": "article"}]]:
        return Article.objects.order_by("id")

    api.get("/articles")(paginate(PageNumberPagination)(articles) if paginated else articles)
    api._register_openapi_routes()
    with TestClient(api) as client:
        response = client.get("/articles")
        assert response.status_code == 200, response.text
        assert (response.json()["items"] if paginated else response.json()) == _narrow(article)
        assert client.get("/docs/openapi.json").status_code == 200


@pytest.mark.parametrize("status_map", [True, False])
def test_dictionary_metadata_keeps_response_constraints(status_map):
    api = BoltAPI(validate_response=True, openapi_config=OpenAPIConfig(title="Counts", version="1"))
    model = Annotated[int, {"label": "count"}, msgspec.Meta(ge=1)]

    @api.get("/count", response_model={200: model} if status_map else model)
    async def count(value: int):
        return value

    api._register_openapi_routes()
    with TestClient(api, raise_server_exceptions=False) as client:
        assert client.get("/count?value=2").json() == 2
        # Status maps document the response. Only a single model validates the body.
        assert client.get("/count?value=0").status_code == (200 if status_map else 500)
        schema = client.get("/docs/openapi.json").json()
    response = schema["paths"]["/count"]["get"]["responses"]["200"]
    assert response["content"]["application/json"]["schema"]["minimum"] == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("error", [ValueError, AttributeError, None])
def test_a_page_with_no_serializer_from_the_override_is_an_error(article, error):
    api = BoltAPI()

    @api.viewset("/articles")
    class ArticleViewSet(ModelViewSet):
        queryset = Article.objects.order_by("id")
        serializer_class = ArticleSerializer
        pagination_class = PageNumberPagination

        def get_serializer_class(self, action=None):
            if self.request.path and error is not None:
                raise error("no serializer")
            return None

    with TestClient(api, raise_server_exceptions=False) as client:
        response = client.get("/articles")

    assert response.status_code == 500
    assert "secret" not in response.text


@pytest.mark.django_db(transaction=True)
def test_viewsets_that_inherit_a_paginated_list_keep_their_own_serializer(article):
    """The classes share the function of the list method, but not its item type."""

    class PaginatedList(ViewSet):
        @paginate(PageNumberPagination)
        async def list(self, request):
            return Article.objects.order_by("id")

    class PublicArticles(PaginatedList):
        serializer_class = ArticleSerializer

    class StaffArticles(PaginatedList):
        serializer_class = StaffArticle

    class UntypedArticles(PaginatedList):
        pass

    api = BoltAPI()
    api.viewset("/public")(PublicArticles)
    api.viewset("/staff")(StaffArticles)
    api.viewset("/untyped")(UntypedArticles)

    with TestClient(api) as client:
        assert client.get("/public").json()["items"] == _narrow(article)
        assert client.get("/staff").json()["items"] == _wide(article)
        # No serializer and no return type: the documented page with all the columns.
        assert client.get("/untyped").json()["items"][0]["author"] == "ana"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("validate_response", [True, False])
@pytest.mark.parametrize("is_route", [True, False], ids=["route", "helper"])
@pytest.mark.parametrize("status_map", [True, False], ids=["status-map", "list"])
def test_a_page_of_a_generic_serializer_sends_no_write_only_field(article, validate_response, is_route, status_map):
    """msgspec encodes a Serializer with all of its fields, so the page must dump it. No other step knows its type."""
    api = BoltAPI(validate_response=validate_response)
    response_model = list[WriteOnlyContent[str]]
    if status_map:
        response_model = {200: response_model}

    @paginate(PageNumberPagination)
    async def list_articles(request):
        return Article.objects.order_by("id")

    if is_route:
        api.get("/articles", response_model=response_model)(list_articles)
    else:
        list_articles.response_model = response_model

        @api.get("/articles")
        async def articles(request):
            return await list_articles(request)

    with TestClient(api) as client:
        assert client.get("/articles").json()["items"] == _narrow(article)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "response_model",
    [
        {200: list[ArticleSerializer]},
        {404: ArticleStruct, 201: list[ArticleSerializer]},
        {404: ArticleStruct, ...: list[ArticleSerializer]},
    ],
    ids=["200", "201", "rest"],
)
def test_a_paginated_function_that_is_not_the_route_reads_its_status_map(article, response_model):
    api = BoltAPI()

    @paginate(PageNumberPagination)
    async def list_articles(request):
        return Article.objects.order_by("id")

    list_articles.response_model = response_model

    @api.get("/articles")
    async def articles(request):
        return await list_articles(request)

    with TestClient(api) as client:
        assert client.get("/articles").json()["items"] == _narrow(article)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("own_paginate", [True, False])
def test_the_serializer_of_the_request_wins_over_the_serializer_of_the_startup(article, own_paginate):
    """The override gives a serializer at startup too. That one is only for the schema."""
    api = BoltAPI()

    async def list_articles(self, request):
        return Article.objects.order_by("id")

    @api.viewset("/articles")
    class ArticleViewSet(ViewSet):
        pagination_class = PageNumberPagination
        list = paginate(PageNumberPagination)(list_articles) if own_paginate else list_articles

        def get_serializer_class(self, action=None):
            try:
                is_staff = self.request.headers.get("x-staff") == "1"
            except LookupError:
                is_staff = True
            return StaffArticle if is_staff else ArticleSerializer

    with TestClient(api) as client:
        assert client.get("/articles").json()["items"] == _narrow(article)
        assert client.get("/articles", headers={"x-staff": "1"}).json()["items"] == _wide(article)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("own_paginate", [True, False])
def test_a_view_with_no_serializer_for_its_list_is_a_500(article, own_paginate):
    api = BoltAPI(validate_response=False)

    async def list_articles(self, request):
        return Article.objects.order_by("id")

    @api.viewset("/articles")
    class ArticleViewSet(ViewSet):
        pagination_class = PageNumberPagination
        list = paginate(PageNumberPagination)(list_articles) if own_paginate else list_articles

        def get_serializer_class(self, action=None):
            return None

    with TestClient(api, raise_server_exceptions=False) as client:
        response = client.get("/articles")

    assert response.status_code == 500
    assert "secret" not in response.text


@pytest.mark.django_db(transaction=True)
def test_the_view_that_runs_the_list_gives_the_serializer(article):
    """The view has a value that __init__ does not set."""
    api = BoltAPI()

    @api.viewset("/articles")
    class ArticleViewSet(ViewSet):
        pagination_class = PageNumberPagination

        async def list(self, request):
            self.item_type = ArticleSerializer
            return Article.objects.order_by("id")

        def get_serializer_class(self, action=None):
            return self.item_type

    with TestClient(api) as client:
        assert client.get("/articles").json()["items"] == _narrow(article)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("kind", [classmethod, staticmethod])
@pytest.mark.parametrize("own_paginate", [True, False])
def test_an_override_that_is_not_an_instance_method_gets_the_list_action(article, kind, own_paginate):
    api = BoltAPI()

    async def list_articles(self, request):
        return Article.objects.order_by("id")

    def by_action(action):
        return ArticleSerializer if action == "list" else StaffArticle

    def of_class(cls, action=None):
        return by_action(action)

    def of_no_object(action=None):
        return by_action(action)

    @api.viewset("/articles")
    class ArticleViewSet(ViewSet):
        pagination_class = PageNumberPagination
        list = paginate(PageNumberPagination)(list_articles) if own_paginate else list_articles
        get_serializer_class = kind(of_class if kind is classmethod else of_no_object)

    with TestClient(api) as client:
        assert client.get("/articles").json()["items"] == _narrow(article)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("base", [Serializer, msgspec.Struct])
def test_a_serializer_class_of_one_request_does_not_stay_in_memory(article, base):
    api = BoltAPI()
    made = weakref.WeakSet()

    @api.viewset("/articles")
    class ArticleViewSet(ViewSet):
        @paginate(PageNumberPagination)
        async def list(self, request):
            return Article.objects.order_by("id")

        def get_serializer_class(self, action=None):
            item_type = type("Item", (base,), {"__annotations__": {"id": int, "title": str}, "__module__": __name__})
            made.add(item_type)
            return item_type

    with TestClient(api) as client:
        for _ in range(400):
            assert client.get("/articles").json()["items"] == _narrow(article)
    gc.collect()

    assert len(made) < 300


type AnnotatedArticles = list[Annotated[ArticleStruct, {}]]
NewArticles = NewType("NewArticles", list[Annotated[ArticleStruct, {}]])


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("model", [list[Annotated[ArticleStruct, {}]] | None, AnnotatedArticles, NewArticles])
@pytest.mark.parametrize("helper", [False, True])
def test_page_metadata_inside_optional_or_alias(article, model, helper):
    api = BoltAPI()

    @paginate(PageNumberPagination)
    async def articles(request):
        return Article.objects.order_by("id")

    if helper:
        articles.response_model = model

        @api.get("/articles")
        async def route(request):
            return await articles(request)
    else:
        api.get("/articles", response_model=model)(articles)

    with TestClient(api) as client:
        assert client.get("/articles").json()["items"] == _narrow(article)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("request_only", [True, False])
def test_request_only_serializer_with_dictionary_metadata(article, request_only):
    api = BoltAPI()

    @api.viewset("/articles")
    class Articles(ViewSet):
        pagination_class = PageNumberPagination

        def get_serializer_class(self):
            if request_only:
                try:
                    _ = self.request
                except LookupError as exc:
                    raise RuntimeError("No request yet") from exc
            return Annotated[ArticleSerializer, {}]

        async def list(self, request):
            return Article.objects.order_by("id")

    with TestClient(api) as client:
        assert client.get("/articles").json()["items"] == _narrow(article)


@pytest.mark.django_db(transaction=True)
def test_page_schema_uses_registered_lookup(article):
    api = BoltAPI(openapi_config=OpenAPIConfig(title="Articles", version="1"))

    @api.viewset("/articles", lookup_field="title")
    class Articles(ViewSet):
        pagination_class = PageNumberPagination

        def get_serializer_class(self):
            return ArticleSerializer if self.lookup_field == "title" else StaffArticle

        async def list(self, request):
            return Article.objects.order_by("id")

    api._register_openapi_routes()
    with TestClient(api) as client:
        assert client.get("/articles").json()["items"] == _narrow(article)
        schema = client.get("/docs/openapi.json").json()
    response = schema["paths"]["/articles"]["get"]["responses"]["200"]
    _assert_page_schema(schema, response, "ArticleSerializer")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("code", [200, ...])
def test_page_status_map_documents_the_envelope(article, code):
    api = BoltAPI(openapi_config=OpenAPIConfig(title="Articles", version="1"))

    @api.get("/articles", response_model={code: list[ArticleStruct], 404: StaffArticle})
    @paginate(PageNumberPagination)
    async def articles(request):
        return Article.objects.order_by("id")

    api._register_openapi_routes()
    with TestClient(api) as client:
        assert client.get("/articles").json()["items"] == _narrow(article)
        schema = client.get("/docs/openapi.json").json()
    responses = schema["paths"]["/articles"]["get"]["responses"]
    error = responses["404"]["content"]["application/json"]["schema"]
    assert error["$ref"] == "#/components/schemas/StaffArticle"
    success = responses["default" if code is ... else "200"]
    _assert_page_schema(schema, success, "ArticleStruct")
