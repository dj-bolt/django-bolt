"""Tests for URL reversing of Bolt routes.

Covers route-name derivation (every derived name is taken verbatim from its
Python identifier, exactly like an explicit ``name=``), opt-in per-API
namespaces, Bolt-to-Django path conversion, and the reverse-only urlpatterns
that ``django_bolt.urls`` contributes to ``ROOT_URLCONF`` so Django's native
``reverse()`` resolves Bolt names.
"""

from __future__ import annotations

import importlib
import sys
import types

import pytest
from django.conf.urls.i18n import i18n_patterns, is_language_prefix_patterns_used
from django.core.exceptions import ImproperlyConfigured
from django.middleware.locale import LocaleMiddleware
from django.test import RequestFactory, override_settings
from django.urls import (
    NoReverseMatch,
    URLResolver,
    clear_script_prefix,
    clear_url_caches,
    include,
    is_valid_path,
    path,
    resolve,
    set_script_prefix,
    translate_url,
)
from django.urls import reverse as django_reverse
from django.utils import translation

import django_bolt.urls as urls_module
from django_bolt import BoltAPI, ViewSet, action
from django_bolt._urlconf import ReverseOnlyURLConf, _to_django_route
from django_bolt.checks import language_prefix_check, multiple_includes_check
from django_bolt.management.commands.runbolt import Command as _Runbolt
from django_bolt.testing import TestClient
from django_bolt.urls import build_urlpatterns
from django_bolt.urls import reverse as bolt_reverse
from django_bolt.urls import reverse_lazy as bolt_reverse_lazy
from django_bolt.urls import translate_url as bolt_translate_url
from django_bolt.views import APIView
from tests.openapi_docs_api import api as openapi_api
from tests.openapi_docs_api import disabled_api as openapi_disabled_api

_urlconf_counter = 0


def _make_urlconf(api: BoltAPI) -> str:
    """Build a reverse-only urlconf from ``api`` and return its importable name.

    A unique module name per call keeps Django's ``get_resolver`` LRU cache from
    serving a stale resolver across tests.
    """
    global _urlconf_counter
    _urlconf_counter += 1
    name = f"tests._tmp_bolt_urlconf_{_urlconf_counter}"
    mod = types.ModuleType(name)
    mod.urlpatterns = build_urlpatterns(api)
    sys.modules[name] = mod
    return name


def _route_metas(api: BoltAPI) -> list[dict]:
    """Return the handler metadata for every registered HTTP route."""
    return [api._handler_meta[handler_id] for _method, _path, handler_id, _fn in api._routes]


@pytest.fixture
def urlconf_factory():
    """Yield a ``_make_urlconf`` wrapper that cleans up its synthetic modules.

    Each call injects a module into ``sys.modules``; without teardown those
    accumulate for the whole session. This tracks every module it creates and
    pops them when the test finishes.
    """
    created: list[str] = []

    def make(api: BoltAPI) -> str:
        name = _make_urlconf(api)
        created.append(name)
        return name

    yield make
    for name in created:
        sys.modules.pop(name, None)


# --- Pure helpers ---------------------------------------------------------


@pytest.mark.parametrize(
    ("bolt_path", "expected"),
    [
        ("/missions/{id}", "missions/<id>"),
        ("/missions/{id:int}", "missions/<id>"),  # router ignores :int; reverse stays untyped
        ("/files/{path:path}", "files/<path:path>"),  # catch-all keeps Django's path converter
        ("/Xray/{id}", "Xray/<id>"),  # only slashes are stripped, not other leading letters
        ("/health", "health"),
        ("/", ""),
    ],
)
def test_to_django_route(bolt_path, expected):
    assert _to_django_route(bolt_path) == expected


# --- Name derivation ------------------------------------------------------


def test_explicit_name_is_kept_verbatim():
    """An explicit name= must not be slugified (matches Django's path(name=...))."""
    api = BoltAPI()

    @api.get("/x", name="user_profile")
    def handler():
        return {}

    meta = _route_metas(api)[0]
    assert meta["name"] == "user_profile"
    assert meta["name_explicit"] is True


def test_derived_name_is_verbatim():
    """A derived name is the bare function identifier, untransformed (like Starlette)."""
    api = BoltAPI()

    @api.get("/y")
    def get_mission():
        return {}

    meta = _route_metas(api)[0]
    assert meta["name"] == "get_mission"
    assert meta["name_explicit"] is False


def test_namespace_is_opt_in():
    """No namespace= means a bare name; setting it namespaces every route."""
    bare = BoltAPI()

    @bare.get("/ping")
    def ping():
        return {}

    assert _route_metas(bare)[0]["namespace"] == ""

    namespaced = BoltAPI(namespace="missions")

    @namespaced.get("/missions/{id}", name="get_mission")
    def get_mission(id: int):
        return {}

    assert _route_metas(namespaced)[0]["namespace"] == "missions"


def test_unnamed_view_is_not_explicit():
    """A view()'s class-name fallback is the verbatim class name, and not explicit."""
    api = BoltAPI()

    @api.view("/items")
    class ItemView(APIView):
        async def get(self, request):
            return {}

        async def post(self, request):
            return {}

    metas = _route_metas(api)
    assert metas, "expected registered routes"
    assert all(m["name"] == "ItemView" for m in metas)
    assert all(m["name_explicit"] is False for m in metas)


def test_named_view_is_verbatim_and_explicit():
    api = BoltAPI()

    @api.view("/items", name="item_box")
    class ItemView(APIView):
        async def get(self, request):
            return {}

    meta = _route_metas(api)[0]
    assert meta["name"] == "item_box"
    assert meta["name_explicit"] is True


def test_viewset_action_names():
    api = BoltAPI()

    @api.viewset("/users", name="user")
    class UserViewSet(ViewSet):
        async def list(self, request):
            return []

        async def retrieve(self, request):
            return {}

        async def partial_update(self, request):
            return {}

    names = {m["name"] for m in _route_metas(api)}
    assert "user-list" in names
    assert "user-retrieve" in names
    assert "user-partial_update" in names
    assert all(m["name_explicit"] for m in _route_metas(api))


def test_unnamed_viewset_derives_class_name_and_is_not_explicit():
    api = BoltAPI()

    @api.viewset("/users")
    class UserViewSet(ViewSet):
        async def list(self, request):
            return []

    meta = _route_metas(api)[0]
    assert meta["name"] == "UserViewSet-list"
    assert meta["name_explicit"] is False


def test_custom_action_reverse_name():
    """@action routes reverse as {base}-{action}, taken verbatim from the method name."""
    api = BoltAPI()

    @api.viewset("/users", name="user")
    class UserViewSet(ViewSet):
        @action(["GET"], detail=False)
        async def recent(self, request):
            return []

    names = {m["name"] for m in _route_metas(api)}
    assert "user-recent" in names


def test_explicit_action_name_is_explicit_on_unnamed_viewset():
    """An @action(name=...) is user-intended, so it stays explicit even when the
    viewset base name is derived from the class name."""
    api = BoltAPI()

    @api.viewset("/users")
    class UserViewSet(ViewSet):
        @action(["GET"], detail=False, name="active")
        async def list_active(self, request):
            return []

    meta = next(m for m in _route_metas(api) if m["name"] == "UserViewSet-active")
    assert meta["name_explicit"] is True


# --- reverse() against the contributed urlpatterns ------------------------


def test_reverse_bare_name(urlconf_factory):
    api = BoltAPI()

    @api.get("/missions/{id}", name="get_mission")
    def get_mission(id: int):
        return {}

    urlconf = urlconf_factory(api)
    assert django_reverse("get_mission", urlconf=urlconf, kwargs={"id": 5}) == "/missions/5"


def test_reverse_namespaced(urlconf_factory):
    """A namespaced API is reversed as namespace:name, and only that way."""
    api = BoltAPI(namespace="missions")

    @api.get("/missions/{id}", name="get_mission")
    def get_mission(id: int):
        return {}

    urlconf = urlconf_factory(api)
    assert django_reverse("missions:get_mission", urlconf=urlconf, kwargs={"id": 5}) == "/missions/5"
    with pytest.raises(NoReverseMatch):
        django_reverse("get_mission", urlconf=urlconf, kwargs={"id": 5})


def test_reverse_websocket_route(urlconf_factory):
    """A WebSocket route has a name for reverse(): the ``name`` argument, or the name of its handler."""
    api = BoltAPI(namespace="chat")

    @api.websocket("/ws/rooms/{room}", name="room_socket")
    async def room(websocket, room: str):
        await websocket.accept()

    @api.websocket("/ws/lobby")
    async def lobby(websocket):
        await websocket.accept()

    urlconf = urlconf_factory(api)
    assert django_reverse("chat:room_socket", urlconf=urlconf, kwargs={"room": "a"}) == "/ws/rooms/a"
    assert django_reverse("chat:lobby", urlconf=urlconf) == "/ws/lobby"
    with pytest.raises(NoReverseMatch):
        django_reverse("chat:room", urlconf=urlconf, kwargs={"room": "a"})


def test_reverse_catch_all_allows_slashes(urlconf_factory):
    """The path converter must accept slashes, matching Bolt's {*name} catch-all."""
    api = BoltAPI()

    @api.get("/files/{path:path}", name="serve_file")
    def serve_file(path: str):
        return {}

    urlconf = urlconf_factory(api)
    assert django_reverse("serve_file", urlconf=urlconf, kwargs={"path": "a/b/c.txt"}) == "/files/a/b/c.txt"


def test_reverse_unknown_name_raises(urlconf_factory):
    api = BoltAPI()

    @api.get("/ping", name="ping")
    def ping():
        return {}

    urlconf = urlconf_factory(api)
    with pytest.raises(NoReverseMatch):
        django_reverse("does_not_exist", urlconf=urlconf)


def test_same_path_multiple_methods_dedupes(urlconf_factory):
    """Two methods on one path share a name and must not collide-error."""
    api = BoltAPI()

    @api.get("/thing", name="thing")
    def read():
        return {}

    @api.post("/thing", name="thing")
    def write():
        return {}

    urlconf = urlconf_factory(api)
    assert django_reverse("thing", urlconf=urlconf) == "/thing"


def test_duplicate_explicit_names_on_different_paths_raise():
    api = BoltAPI()

    @api.get("/a", name="dup")
    def a():
        return {}

    @api.post("/b", name="dup")
    def b():
        return {}

    with pytest.raises(ImproperlyConfigured, match=r"Duplicate route name 'dup' maps to both"):
        build_urlpatterns(api)


def test_explicit_name_overrides_derived_collision(urlconf_factory):
    """An explicit name wins over a derived name that resolves to the same key."""
    api = BoltAPI()

    # Derived name "thing" on /derived (non-explicit).
    @api.get("/derived", name=None)
    def thing():
        return {}

    # Explicit name "thing" on /explicit.
    @api.get("/explicit", name="thing")
    def other():
        return {}

    urlconf = urlconf_factory(api)
    assert django_reverse("thing", urlconf=urlconf) == "/explicit"


def test_unnamed_websocket_and_repeated_routes_do_not_hide_later_names(urlconf_factory):
    """Skipped and deduplicated routes must not stop the scan of later routes."""
    api = BoltAPI()

    @api.get("/empty", name="")
    def empty():
        return {}

    @api.get("/same")
    def same_get():
        return {}

    @api.post("/same", name="same_get")
    def same_post():
        return {}

    @api.websocket("/ws", name="chat")
    async def chat(ws):
        pass

    @api.get("/last", name="last")
    def last():
        return {}

    urlconf = urlconf_factory(api)
    assert django_reverse("same_get", urlconf=urlconf) == "/same"
    assert django_reverse("chat", urlconf=urlconf) == "/ws"
    assert django_reverse("last", urlconf=urlconf) == "/last"


def test_first_derived_name_wins_over_later_derived_name(urlconf_factory):
    api = BoltAPI()

    @api.get("/first")
    def thing():
        return {}

    def make_second():
        @api.get("/second")
        def thing():
            return {}

    make_second()

    assert django_reverse("thing", urlconf=urlconf_factory(api)) == "/first"


def test_second_explicit_name_after_override_raises_with_namespace_label():
    api = BoltAPI(namespace="ns")

    @api.get("/derived")
    def thing():
        return {}

    @api.get("/one", name="thing")
    def one():
        return {}

    @api.get("/two", name="thing")
    def two():
        return {}

    with pytest.raises(ImproperlyConfigured, match=r"Duplicate route name 'ns:thing' maps to both '/?one' and '/?two'"):
        build_urlpatterns(api)


# --- Language-prefixed routes ---------------------------------------------

_LANGUAGE_SETTINGS = {
    "BOLT_LANGUAGE_PREFIX": "lang",
    "LANGUAGE_CODE": "en",
    "LANGUAGES": [("en", "English"), ("es", "Spanish")],
}


def _localized_api() -> BoltAPI:
    """An API with localized and regular routes."""
    api = BoltAPI()

    @api.get("/{lang}", name="home")
    def home(lang: str):
        return {}

    @api.get("/{lang}/items", name="items")
    def items(lang: str):
        return {}

    @api.get("/health", name="health")
    def health():
        return {}

    @api.get("/items/{lang}", name="items_by_lang")
    def items_by_lang(lang: str):
        return {}

    return api


def _ping_api() -> BoltAPI:
    api = BoltAPI()

    @api.get("/ping", name="ping")
    def ping():
        return {}

    return api


def test_no_language_prefix_keeps_patterns_flat(urlconf_factory):
    """Without the setting, the patterns are unchanged and have no i18n resolver."""
    urlconf = urlconf_factory(_localized_api())
    patterns = sys.modules[urlconf].urlpatterns
    assert patterns
    assert all(not isinstance(pattern, URLResolver) for pattern in patterns)
    assert django_reverse("items", urlconf=urlconf, kwargs={"lang": "en"}) == "/en/items"


@override_settings(**_LANGUAGE_SETTINGS)
def test_language_prefix_wraps_localized_routes_in_i18n_resolver(urlconf_factory):
    urlconf = urlconf_factory(_localized_api())
    patterns = sys.modules[urlconf].urlpatterns
    assert isinstance(patterns[-1], URLResolver)
    assert all(not isinstance(pattern, URLResolver) for pattern in patterns[:-1])


@override_settings(**_LANGUAGE_SETTINGS)
def test_language_prefix_localizes_only_the_first_segment(urlconf_factory):
    urlconf = urlconf_factory(_localized_api())
    with translation.override("es"):
        assert bolt_reverse("items", urlconf=urlconf) == "/es/items"
        assert bolt_reverse("health", urlconf=urlconf) == "/health"
        # {lang} is not the first segment, so it stays a normal path parameter.
        assert bolt_reverse("items_by_lang", urlconf=urlconf, lang="es") == "/items/es"


@override_settings(**_LANGUAGE_SETTINGS)
def test_language_prefix_default_language_is_prefixed(urlconf_factory):
    """prefix_default_language=True gives the default language a prefix too."""
    urlconf = urlconf_factory(_localized_api())
    with translation.override("en"):
        assert bolt_reverse("items", urlconf=urlconf) == "/en/items"
    with translation.override("es"):
        assert bolt_reverse("items", urlconf=urlconf) == "/es/items"


@override_settings(**_LANGUAGE_SETTINGS)
def test_language_prefix_home_strips_trailing_slash(urlconf_factory):
    """i18n_patterns makes the empty route "/en/"; Bolt serves "/en"."""
    urlconf = urlconf_factory(_localized_api())
    with translation.override("en"):
        assert django_reverse("home", urlconf=urlconf) == "/en/"
        assert bolt_reverse("home", urlconf=urlconf) == "/en"
        assert bolt_reverse("home", urlconf=urlconf, query={"a": "1"}, fragment="top") == "/en?a=1#top"
    with translation.override("es"):
        assert django_reverse("home", urlconf=urlconf) == "/es/"
        assert bolt_reverse("home", urlconf=urlconf) == "/es"


@override_settings(**_LANGUAGE_SETTINGS)
def test_language_prefix_translate_url(urlconf_factory):
    urlconf = urlconf_factory(_localized_api())
    with override_settings(ROOT_URLCONF=urlconf):
        # translate_url resolves the path in the active language, then reverses
        # it in the target language.
        with translation.override("en"):
            assert translate_url("/en/items", "es") == "/es/items"
        with translation.override("es"):
            assert translate_url("/es/items", "en") == "/en/items"


@override_settings(**_LANGUAGE_SETTINGS)
def test_bolt_translate_url_root(urlconf_factory):
    """The wrapper translates the bare root, which django.urls.translate_url cannot."""
    urlconf = urlconf_factory(_localized_api())
    with override_settings(ROOT_URLCONF=urlconf), translation.override("en"):
        assert translate_url("/en", "es") == "/en"  # Django's version cannot resolve it
        assert bolt_translate_url("/en", "es") == "/es"
        assert bolt_translate_url("/en/", "es") == "/es"
        # An identity translation is a success, so the root correction applies.
        assert bolt_translate_url("/en/", "en") == "/en"
    with override_settings(ROOT_URLCONF=urlconf), translation.override("es"):
        assert bolt_translate_url("/es", "en") == "/en"


@override_settings(**_LANGUAGE_SETTINGS)
def test_bolt_translate_url_keeps_path_and_query(urlconf_factory):
    urlconf = urlconf_factory(_localized_api())
    with override_settings(ROOT_URLCONF=urlconf), translation.override("en"):
        assert bolt_translate_url("/en/items?a=1", "es") == "/es/items?a=1"
        assert bolt_translate_url("/unknown", "es") == "/unknown"


@override_settings(**_LANGUAGE_SETTINGS)
def test_language_root_reverse_with_script_prefix(urlconf_factory):
    """The language root is corrected under Django's script prefix too."""
    api = BoltAPI()

    @api.get("/{lang}", name="home")
    def home(lang: str):
        return {}

    urlconf = urlconf_factory(api)
    set_script_prefix("/app/")
    try:
        with translation.override("en"):
            assert bolt_reverse("home", urlconf=urlconf) == "/app/en"
    finally:
        clear_script_prefix()


@override_settings(**_LANGUAGE_SETTINGS)
def test_bolt_translate_url_with_script_prefix(urlconf_factory):
    """translate_url handles the script prefix that reverse() adds."""
    urlconf = urlconf_factory(_localized_api())
    set_script_prefix("/app/")
    try:
        with override_settings(ROOT_URLCONF=urlconf), translation.override("en"):
            assert bolt_translate_url("/app/en/items", "es") == "/app/es/items"
            assert bolt_translate_url("/app/en", "es") == "/app/es"
    finally:
        clear_script_prefix()


@override_settings(**_LANGUAGE_SETTINGS)
def test_reverse_keeps_the_slash_of_an_ordinary_route():
    """Only a Bolt language root loses its slash."""
    urlconf = _patterns_urlconf([path("en/", lambda _request: None, name="english")])
    with translation.override("en"):
        assert bolt_reverse("english", urlconf=urlconf) == "/en/"


@override_settings(**_LANGUAGE_SETTINGS)
def test_reverse_keeps_the_slash_of_a_shadowed_ordinary_route():
    """The Bolt root is first, but the reversed name is not its name."""
    patterns = [*build_urlpatterns(_localized_api()), path("en/", lambda _request: None, name="english")]
    urlconf = _patterns_urlconf(patterns)
    with translation.override("en"):
        assert resolve("/en/", urlconf=urlconf).url_name == "home"
        assert bolt_reverse("english", urlconf=urlconf) == "/en/"


@override_settings(**_LANGUAGE_SETTINGS)
def test_reverse_keeps_the_slash_when_an_ordinary_route_shares_the_name(urlconf_factory):
    """An ordinary route with the name and path of a Bolt root keeps its slash."""
    api = BoltAPI()

    @api.get("/{lang}", name="home")
    def home(lang: str):
        return {}

    patterns = [path("en/", lambda _request: None, name="home"), *build_urlpatterns(api)]
    urlconf = _patterns_urlconf(patterns)
    with translation.override("en"):
        assert resolve("/en/", urlconf=urlconf).func.__name__ == "<lambda>"
        assert bolt_reverse("home", urlconf=urlconf) == "/en/"


@override_settings(**_LANGUAGE_SETTINGS)
def test_bolt_translate_url_keeps_the_input_without_a_root(urlconf_factory):
    """Django returns the provisional "/en/" when it cannot resolve the root: keep "/en"."""
    api = BoltAPI()

    @api.get("/{lang}/items", name="items")
    def items(lang: str):
        return {}

    urlconf = urlconf_factory(api)
    with override_settings(ROOT_URLCONF=urlconf), translation.override("en"):
        assert bolt_translate_url("/en", "es") == "/en"


@override_settings(**_LANGUAGE_SETTINGS)
def test_bolt_reverse_lazy(urlconf_factory):
    urlconf = urlconf_factory(_localized_api())
    with translation.override("es"):
        assert str(bolt_reverse_lazy("items", urlconf=urlconf)) == "/es/items"


@override_settings(**_LANGUAGE_SETTINGS)
def test_language_prefix_namespaced(urlconf_factory):
    api = BoltAPI(namespace="items")

    @api.get("/{lang}/items/{id}", name="detail")
    def detail(lang: str, id: int):
        return {}

    urlconf = urlconf_factory(api)
    with translation.override("es"):
        assert bolt_reverse("items:detail", urlconf=urlconf, id=5) == "/es/items/5"


@override_settings(**_LANGUAGE_SETTINGS)
def test_language_prefix_namespaced_mixed_routes(urlconf_factory):
    """The flat and localized routes of one namespace share one resolver."""
    api = BoltAPI(namespace="shop")

    @api.get("/health", name="health")
    def health():
        return {}

    @api.get("/{lang}/items", name="items")
    def items(lang: str):
        return {}

    urlconf = urlconf_factory(api)
    with translation.override("en"):
        assert django_reverse("shop:health", urlconf=urlconf) == "/health"
        assert django_reverse("shop:items", urlconf=urlconf) == "/en/items"


@override_settings(**_LANGUAGE_SETTINGS)
def test_language_prefix_catch_all(urlconf_factory):
    api = BoltAPI()

    @api.get("/{lang}/files/{path:path}", name="serve_file")
    def serve_file(lang: str, path: str):
        return {}

    urlconf = urlconf_factory(api)
    with translation.override("en"):
        assert bolt_reverse("serve_file", urlconf=urlconf, path="a/b/c.txt") == "/en/files/a/b/c.txt"


@pytest.mark.parametrize("value", [True, "", "lang-name", "lang name", "1lang", "bad/name", "bad{name}", "bad:name", 3])
def test_invalid_language_prefix_raises(value):
    with override_settings(BOLT_LANGUAGE_PREFIX=value), pytest.raises(ImproperlyConfigured):
        build_urlpatterns(_ping_api())


def test_language_prefix_needs_use_i18n():
    with override_settings(BOLT_LANGUAGE_PREFIX="lang", USE_I18N=False), pytest.raises(ImproperlyConfigured):
        build_urlpatterns(_ping_api())


def test_language_root_keeps_slash_without_setting(urlconf_factory):
    """Without BOLT_LANGUAGE_PREFIX, reverse() does not correct a "/en/" route."""
    api = BoltAPI(trailing_slash="keep")

    @api.get("/{lang}/", name="lang_root")
    def lang_root(lang: str):
        return {}

    urlconf = urlconf_factory(api)
    assert bolt_reverse("lang_root", urlconf=urlconf, lang="en") == "/en/"


@override_settings(**_LANGUAGE_SETTINGS)
def test_registered_trailing_slash_is_kept(urlconf_factory):
    """The trailing slash of a route comes from BoltAPI(trailing_slash=...)."""
    api = BoltAPI(trailing_slash="keep")

    @api.get("/{lang}/items/", name="items")
    def items(lang: str):
        return {}

    urlconf = urlconf_factory(api)
    with translation.override("en"):
        assert bolt_reverse("items", urlconf=urlconf) == "/en/items/"


def test_bolt_reverse_unfolded_kwargs(urlconf_factory):
    api = BoltAPI()

    @api.get("/missions/{id}", name="get_mission")
    def get_mission(id: int):
        return {}

    urlconf = urlconf_factory(api)
    assert bolt_reverse("get_mission", urlconf=urlconf, id=5) == "/missions/5"


def test_bolt_reverse_query_and_fragment(urlconf_factory):
    api = BoltAPI()

    @api.get("/missions/{id}", name="get_mission")
    def get_mission(id: int):
        return {}

    urlconf = urlconf_factory(api)
    url = bolt_reverse("get_mission", urlconf=urlconf, kwargs={"id": 5}, query={"a": "1"}, fragment="top")
    assert url == "/missions/5?a=1#top"


def test_bolt_reverse_second_positional_is_the_urlconf(urlconf_factory):
    """The signature is Django's: urlconf is positional."""
    urlconf = urlconf_factory(_ping_api())
    assert bolt_reverse("ping", urlconf) == "/ping"


def test_bolt_reverse_args_keyword(urlconf_factory):
    """The route arguments stay available as a keyword."""
    api = BoltAPI()

    @api.get("/missions/{id}", name="get_mission")
    def get_mission(id: int):
        return {}

    urlconf = urlconf_factory(api)
    assert bolt_reverse("get_mission", urlconf, args=(5,)) == "/missions/5"


def test_bolt_reverse_rejects_duplicate_kwargs(urlconf_factory):
    urlconf = urlconf_factory(_ping_api())
    with pytest.raises(TypeError):
        bolt_reverse("ping", urlconf=urlconf, kwargs={"id": 5}, id=5)


# --- Slash-less language root ---------------------------------------------


@override_settings(**_LANGUAGE_SETTINGS)
def test_language_root_resolves_without_slash(urlconf_factory):
    """The i18n root only matches "/en/"; the real "/en" pattern also exists."""
    urlconf = urlconf_factory(_localized_api())
    assert resolve("/en", urlconf=urlconf).url_name == "home"
    assert resolve("/es", urlconf=urlconf).url_name == "home"
    assert is_valid_path("/en", urlconf=urlconf)
    assert is_valid_path("/en/", urlconf=urlconf)
    assert not is_valid_path("/xx", urlconf=urlconf)


@override_settings(
    BOLT_LANGUAGE_PREFIX="lang",
    LANGUAGE_CODE="en",
    LANGUAGES=[("en", "English"), ("pt-br", "Portuguese (Brazil)"), ("en-gb", "British English")],
)
@pytest.mark.parametrize("code", ["pt-br", "en-gb"])
def test_language_root_resolves_regional_language_codes(code, urlconf_factory):
    """A regional code such as pt-br passes the converter, as it does in Django."""
    urlconf = urlconf_factory(_localized_api())
    assert resolve(f"/{code}", urlconf=urlconf).url_name == "home"


@override_settings(**_LANGUAGE_SETTINGS)
def test_language_root_reverse_prefers_i18n_pattern(urlconf_factory):
    """reverse() without a language kwarg must keep the i18n pattern."""
    urlconf = urlconf_factory(_localized_api())
    with translation.override("es"):
        assert django_reverse("home", urlconf=urlconf) == "/es/"
        assert django_reverse("home", urlconf=urlconf, kwargs={"lang": "en"}) == "/en"


@override_settings(**_LANGUAGE_SETTINGS)
def test_language_root_namespaced_resolves_without_slash(urlconf_factory):
    """The twin of a namespaced root shares its resolver, so both forms work."""
    api = BoltAPI(namespace="shop")

    @api.get("/{lang}", name="home")
    def home(lang: str):
        return {}

    urlconf = urlconf_factory(api)
    assert resolve("/en/", urlconf=urlconf).namespace == "shop"
    assert is_valid_path("/en", urlconf=urlconf)
    with translation.override("en"):
        assert django_reverse("shop:home", urlconf=urlconf) == "/en/"
        assert django_reverse("shop:home", urlconf=urlconf, kwargs={"lang": "en"}) == "/en"
        assert bolt_reverse("shop:home", urlconf=urlconf) == "/en"


@override_settings(**_LANGUAGE_SETTINGS)
def test_language_root_correction_follows_the_registered_slash(urlconf_factory):
    """Only the root that Bolt serves without a slash gets the slash-less twin."""
    api = BoltAPI(trailing_slash="keep")

    @api.get("/{lang}", name="home")
    def home(lang: str):
        return {}

    @api.get("/{lang}/", name="index")
    def index(lang: str):
        return {}

    urlconf = urlconf_factory(api)
    with translation.override("en"):
        assert resolve("/en/", urlconf=urlconf).url_name == "home"
        assert bolt_reverse("home", urlconf=urlconf) == "/en"
        assert bolt_reverse("index", urlconf=urlconf) == "/en/"


@override_settings(**_LANGUAGE_SETTINGS)
def test_language_root_with_append_keeps_the_slash(urlconf_factory):
    """With "append", Bolt serves "/en/", so the helper keeps the slash."""
    api = BoltAPI(trailing_slash="append")

    @api.get("/{lang}", name="home")
    def home(lang: str):
        return {}

    urlconf = urlconf_factory(api)
    with override_settings(ROOT_URLCONF=urlconf), translation.override("en"):
        assert bolt_reverse("home", urlconf=urlconf) == "/en/"
        assert bolt_translate_url("/en/", "es") == "/es/"


@override_settings(**_LANGUAGE_SETTINGS)
def test_language_root_twin_keeps_the_mount_arguments():
    """The twin check reuses the arguments that the mount captured, such as a tenant."""
    api = BoltAPI()

    @api.get("/{lang}", name="home")
    def home(lang: str):
        return {}

    urlconf = _patterns_urlconf([path("<tenant>/", api.urls)])
    with translation.override("en"):
        assert bolt_reverse("home", urlconf=urlconf, tenant="acme") == "/acme/en"


@override_settings(**_LANGUAGE_SETTINGS)
def test_language_root_twin_uses_current_app():
    """The twin reverses in the namespace instance that the caller selected."""
    api = BoltAPI(namespace="shop")

    @api.get("/{lang}", name="home")
    def home(lang: str):
        return {}

    patterns = [
        path("a/", (api.urls[0], "shop", "a")),
        path("b/", (api.urls[0], "shop", "b")),
    ]
    urlconf = _patterns_urlconf(patterns)
    with translation.override("en"):
        assert django_reverse("shop:home", urlconf=urlconf, current_app="a") == "/a/en/"
        assert bolt_reverse("shop:home", urlconf=urlconf, current_app="a") == "/a/en"
        assert bolt_reverse("shop:home", urlconf=urlconf, current_app="b") == "/b/en"


# --- prefix_default_language=False is rejected ----------------------------


def _i18n_urlconf(prefix_default_language: bool) -> str:
    global _urlconf_counter
    _urlconf_counter += 1
    name = f"tests._tmp_bolt_i18n_urlconf_{_urlconf_counter}"
    mod = types.ModuleType(name)
    mod.urlpatterns = i18n_patterns(path("x/", lambda _request: None), prefix_default_language=prefix_default_language)
    sys.modules[name] = mod
    return name


def test_prefix_default_language_false_is_an_error():
    urlconf = _i18n_urlconf(False)
    with override_settings(BOLT_LANGUAGE_PREFIX="lang", ROOT_URLCONF=urlconf, BOLT_API=["tests.openapi_docs_api:api"]):
        errors = language_prefix_check(None)
    assert [error.id for error in errors] == ["django_bolt.E001"]


def test_prefix_default_language_false_without_localized_routes_is_fine():
    """Flat Bolt routes do not need the language segment, so the setting is not an error."""
    urlconf = _i18n_urlconf(False)
    with override_settings(
        BOLT_LANGUAGE_PREFIX="lang", ROOT_URLCONF=urlconf, BOLT_API=["tests.test_url_reverse:_flat_api"]
    ):
        assert language_prefix_check(None) == []


def test_prefix_default_language_true_is_fine():
    urlconf = _i18n_urlconf(True)
    with override_settings(BOLT_LANGUAGE_PREFIX="lang", ROOT_URLCONF=urlconf, BOLT_API=["tests.openapi_docs_api:api"]):
        assert language_prefix_check(None) == []


def test_prefix_default_language_false_with_a_mounted_api():
    """An API that only api.urls mounts still needs the default language prefix."""
    urlconf = _patterns_urlconf([*i18n_patterns(path("api/", _root_api.urls), prefix_default_language=False)])
    with override_settings(BOLT_LANGUAGE_PREFIX="lang", ROOT_URLCONF=urlconf, BOLT_API=[]):
        urls_module._patterns.forget()
        errors = language_prefix_check(None)
    assert [error.id for error in errors] == ["django_bolt.E001"]


def test_language_prefix_check_without_setting():
    urlconf = _i18n_urlconf(False)
    with override_settings(ROOT_URLCONF=urlconf):
        assert language_prefix_check(None) == []


# --- Root URLconf integration ---------------------------------------------


def _root_urlconf(*, prefix_default_language: bool = True) -> str:
    """A project URLconf that splices django_bolt.urls, as the docs say."""
    global _urlconf_counter
    _urlconf_counter += 1
    name = f"tests._tmp_bolt_root_urlconf_{_urlconf_counter}"
    mod = types.ModuleType(name)
    # The patterns depend on the settings, and the module-level patterns cache
    # them. Forget them, as a new project process would read them fresh.
    urls_module._patterns.forget()
    patterns = [*urls_module.urlpatterns]
    mod.urlpatterns = patterns if prefix_default_language else i18n_patterns(*patterns, prefix_default_language=False)
    sys.modules[name] = mod
    return name


def test_root_urlconf_splices_while_it_imports(tmp_path, monkeypatch):
    """The documented splice must import: the patterns load after the root URLconf is done."""
    (tmp_path / "bolt_root_urls.py").write_text(
        "from django_bolt.urls import urlpatterns as bolt_urlpatterns\nurlpatterns = [*bolt_urlpatterns]\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    with override_settings(
        **_LANGUAGE_SETTINGS,
        BOLT_API=["tests.openapi_docs_api:api"],
        ROOT_URLCONF="bolt_root_urls",
    ):
        clear_url_caches()
        try:
            module = importlib.import_module("bolt_root_urls")
            assert is_language_prefix_patterns_used("bolt_root_urls") == (True, True)
            assert module.urlpatterns
            assert is_valid_path("/en/about", "bolt_root_urls")
        finally:
            sys.modules.pop("bolt_root_urls", None)
            is_language_prefix_patterns_used.cache_clear()
            clear_url_caches()


@override_settings(**_LANGUAGE_SETTINGS, BOLT_API=["tests.openapi_docs_api:api"])
def test_spliced_urlconf_exposes_i18n_patterns_at_the_root():
    """Unpacking urlpatterns puts i18n_patterns() at the root, where Django finds it."""
    urlconf = _root_urlconf()
    assert is_language_prefix_patterns_used(urlconf) == (True, True)


@override_settings(**_LANGUAGE_SETTINGS, BOLT_API=["tests.openapi_docs_api:api"])
def test_locale_middleware_reads_the_spliced_language_prefix():
    """The language of the path wins over Accept-Language, because the root has i18n_patterns()."""
    urlconf = _root_urlconf()
    request = RequestFactory().get("/es/items", headers={"accept-language": "en"})
    with override_settings(ROOT_URLCONF=urlconf):
        LocaleMiddleware(lambda _request: None).process_request(request)
        try:
            assert request.LANGUAGE_CODE == "es"
            assert translation.get_language() == "es"
        finally:
            translation.deactivate()


@override_settings(**_LANGUAGE_SETTINGS, BOLT_API=["tests.openapi_docs_api:api"])
def test_language_prefix_check_reads_the_spliced_root_urlconf():
    """The check sees the root i18n_patterns(), so it reports the false setting."""
    urlconf = _root_urlconf(prefix_default_language=False)
    with override_settings(ROOT_URLCONF=urlconf):
        errors = language_prefix_check(None)
    assert [error.id for error in errors] == ["django_bolt.E001"]


_flat_api = BoltAPI()


@_flat_api.get("/health", name="health")
def _health():
    return {}


@override_settings(**{**_LANGUAGE_SETTINGS, "BOLT_API": ["tests.test_url_reverse:_flat_api"]})
def test_language_prefix_check_accepts_flat_routes():
    """A URLconf with only flat Bolt routes has no language patterns to expose."""
    urlconf = _patterns_urlconf([path("", include("django_bolt.urls"))])
    with override_settings(ROOT_URLCONF=urlconf):
        urls_module._patterns.forget()
        assert language_prefix_check(None) == []


_root_api = BoltAPI()


@_root_api.get("/{lang}", name="home")
def _root_home(lang: str):
    return {}


@override_settings(**{**_LANGUAGE_SETTINGS, "BOLT_API": ["tests.test_url_reverse:_root_api"]})
def test_language_root_reverse_under_an_include_prefix():
    """The slash-less root is corrected below an include prefix too."""
    urlconf = _patterns_urlconf([path("api/", include("django_bolt.urls"))])
    with override_settings(ROOT_URLCONF=urlconf), translation.override("en"):
        urls_module._patterns.forget()
        assert bolt_reverse("home") == "/api/en"
        assert bolt_translate_url("/api/en", "es") == "/api/es"
        with TestClient(_root_api) as client:
            assert client.get("/api/en").status_code == 200
            assert client.get("/en").status_code == 404


@override_settings(**{**_LANGUAGE_SETTINGS, "BOLT_API": ["tests.openapi_docs_api:api"]})
def test_language_prefix_check_reports_hidden_i18n_patterns():
    """An include hides i18n_patterns() below the root, so LocaleMiddleware misses it."""
    urlconf = _patterns_urlconf([path("", include("django_bolt.urls"))])
    with override_settings(ROOT_URLCONF=urlconf):
        urls_module._patterns.forget()
        errors = language_prefix_check(None)
    assert [error.id for error in errors] == ["django_bolt.E002"]


@override_settings(**{**_LANGUAGE_SETTINGS, "BOLT_API": ["tests.openapi_docs_api:api"]})
def test_language_prefix_check_reports_hidden_patterns_beside_root_i18n():
    """An unrelated root i18n_patterns() does not expose the Bolt language patterns."""
    urlconf = _patterns_urlconf(
        [
            path("api/", include("django_bolt.urls")),
            *i18n_patterns(path("x/", lambda _request: None)),
        ]
    )
    with override_settings(ROOT_URLCONF=urlconf):
        urls_module._patterns.forget()
        errors = language_prefix_check(None)
    assert [error.id for error in errors] == ["django_bolt.E002"]


def test_multiple_includes_warn():
    """The docs mirror is one shared set, but Bolt serves it under the first prefix."""
    urlconf = _patterns_urlconf([path("", include("django_bolt.urls")), path("api/", include("django_bolt.urls"))])
    with override_settings(ROOT_URLCONF=urlconf):
        assert [warning.id for warning in multiple_includes_check(None)] == ["django_bolt.W001"]


def test_one_include_does_not_warn():
    urlconf = _patterns_urlconf([path("api/", include("django_bolt.urls"))])
    with override_settings(ROOT_URLCONF=urlconf):
        assert multiple_includes_check(None) == []


# --- OpenAPI docs routes --------------------------------------------------

_OPENAPI_SETTINGS = {**_LANGUAGE_SETTINGS, "BOLT_API": ["tests.openapi_docs_api:api"]}


def _patterns_urlconf(patterns) -> str:
    global _urlconf_counter
    _urlconf_counter += 1
    name = f"tests._tmp_bolt_patterns_urlconf_{_urlconf_counter}"
    mod = types.ModuleType(name)
    mod.urlpatterns = patterns
    sys.modules[name] = mod
    return name


@override_settings(**_OPENAPI_SETTINGS)
def test_openapi_routes_are_mirrored_with_language_prefix():
    """Every docs route the registrar serves is a valid path, outside i18n."""
    urlconf = _patterns_urlconf(list(ReverseOnlyURLConf(_Runbolt)))
    for docs_path in ("/docs", "/docs/openapi.json", "/docs/openapi.yaml", "/docs/redoc", "/docs/scalar"):
        assert is_valid_path(docs_path, urlconf), docs_path


@override_settings(BOLT_API=["tests.openapi_docs_api:api"])
def test_docs_follow_an_include_prefix_once():
    """The docs mirror inside the include, so its prefix is not applied twice."""
    urlconf = _patterns_urlconf([path("api/", include("django_bolt.urls"))])
    with override_settings(ROOT_URLCONF=urlconf):
        urls_module._patterns.forget()
        assert is_valid_path("/api/docs", urlconf)
        assert not is_valid_path("/api/api/docs", urlconf)


@override_settings(**{**_LANGUAGE_SETTINGS, "BOLT_API": ["tests.openapi_docs_api:disabled_api"]})
def test_disabled_openapi_adds_no_docs_patterns():
    urlconf = _patterns_urlconf(list(ReverseOnlyURLConf(_Runbolt)))
    assert not is_valid_path("/docs", urlconf)
    assert not is_valid_path("/docs/openapi.json", urlconf)


@override_settings(
    **{
        **_LANGUAGE_SETTINGS,
        "BOLT_API": ["tests.openapi_docs_api:disabled_api", "tests.openapi_docs_api:api"],
    }
)
def test_docs_follow_the_first_served_api_configuration():
    """The mounted API disables docs and comes first, so a later API cannot add them."""
    root = _patterns_urlconf([path("mounted/", openapi_disabled_api.urls)])
    with override_settings(ROOT_URLCONF=root):
        urls_module._patterns.forget()
        urlconf = _patterns_urlconf(list(ReverseOnlyURLConf(_Runbolt)))
    assert not is_valid_path("/docs", urlconf)


@override_settings(**_OPENAPI_SETTINGS)
def test_docs_endpoint_serves_the_application_routes():
    """Reading the reverse-only URLconf must not take the docs, or their schema, from the API."""
    routes = len(openapi_api._routes)
    list(ReverseOnlyURLConf(_Runbolt))
    assert len(openapi_api._routes) == routes

    with TestClient(openapi_api) as client:
        response = client.get("/docs/openapi.json")
    assert response.status_code == 200
    assert "/{lang}/about" in response.json()["paths"]
