"""Mount a ``BoltAPI`` from Django's URLconf.

``path("missions/", api.urls)`` puts an API in the URLconf. At startup, Bolt
walks the resolver of ``ROOT_URLCONF`` one time. For each API that it finds,
it records the prefix of the include and the namespaces above it. Bolt then
serves each route of the API at the path that ``reverse()`` gives: ``"/"``,
then the prefix, then the route path without its leading slash.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.conf.urls.i18n import i18n_patterns
from django.core.exceptions import ImproperlyConfigured
from django.http import Http404
from django.urls import URLResolver, get_resolver, include, path, register_converter
from django.urls.converters import StringConverter
from django.urls.resolvers import LocalePrefixPattern, RegexPattern, RoutePattern
from django.utils.functional import Promise
from django.utils.translation import get_language_from_path

if TYPE_CHECKING:
    from django_bolt.api import BoltAPI
    from django_bolt.management.commands.runbolt import Command

# The module that gives reverse-only names to the APIs that the URLconf does not mount.
REVERSE_ONLY_URLCONF = "django_bolt.urls"
_INCLUDE_REVERSE_ONLY = f"include({REVERSE_ONLY_URLCONF!r})"

# A parameter of a Django route, as Django's RoutePattern parses it.
_ROUTE_PARAMETER = re.compile(r"<(?:(?P<converter>[^>:]+):)?(?P<parameter>[^>]+)>")


# Bolt path params use matchit ``{name}`` syntax. Only ``{name:path}`` is special
# (a catch-all that matches ``/``); the router ignores every other ``:type``, so we
# map catch-alls to Django's ``path`` converter and leave the rest untyped.
_PARAM_RE = re.compile(r"\{([^}:]+)(?::([^}]+))?\}")


# The converter of the slash-less language root. It accepts only the codes that
# Django's language-prefix resolution accepts.
_LANGUAGE_CONVERTER = "bolt_language"


class _LanguageConverter:
    # The shape of Django's ``language_code_prefix_re``. The methods below
    # decide which codes are supported.
    regex = r"\w+(?:[@-]\w+){0,2}"

    def to_python(self, value: str) -> str:
        if not get_language_from_path(f"/{value}/"):
            raise ValueError(value)
        return value

    def to_url(self, value: str) -> str:
        if not get_language_from_path(f"/{value}/"):
            raise ValueError(value)
        return value


_converter_registered = False


def _register_language_converter() -> None:
    """Register the converter once. Django rejects a second registration."""
    global _converter_registered
    if not _converter_registered:
        register_converter(_LanguageConverter, _LANGUAGE_CONVERTER)
        _converter_registered = True


def _language_prefix() -> str | None:
    """Read and validate ``BOLT_LANGUAGE_PREFIX``."""
    prefix = getattr(settings, "BOLT_LANGUAGE_PREFIX", None)
    if prefix is None:
        return None
    if not isinstance(prefix, str) or not prefix.isidentifier():
        raise ImproperlyConfigured(
            "BOLT_LANGUAGE_PREFIX must be unset or the name of a Bolt path parameter, "
            f"a valid Python identifier, got {prefix!r}."
        )
    if not settings.USE_I18N:
        raise ImproperlyConfigured("BOLT_LANGUAGE_PREFIX needs USE_I18N=True.")
    return prefix


def _is_localized(route: str, prefix: str) -> bool:
    """Return whether the Django ``route`` starts with the ``<prefix>`` segment."""
    first, _, _rest = route.partition("/")
    return first == f"<{prefix}>"


def _strip_language_prefix(route: str, prefix: str) -> str:
    """Remove the leading ``<prefix>`` segment from the Django ``route``."""
    rest = route.removeprefix(f"<{prefix}>")
    # Remove the separator only: a second slash is part of the mounted path.
    return rest[1:] if rest.startswith("/") else rest


def _to_django_route(bolt_path: str) -> str:
    """Convert a Bolt path to a Django route: ``/files/{p:path}`` -> ``files/<path:p>``."""

    def _convert(match: re.Match) -> str:
        name, converter = match.group(1), match.group(2)
        return f"<path:{name}>" if converter == "path" else f"<{name}>"

    return _PARAM_RE.sub(_convert, bolt_path).lstrip("/")


def _reverse_only_view(*args, **kwargs):
    raise Http404("reverse-only Bolt route")


def _language_root_view(*args, **kwargs):
    # A distinct view: the URL helpers correct the slash only on a language root.
    raise Http404("reverse-only Bolt language root")


def _iter_named_routes(api, *, by_mount: bool):
    """Yield ``(namespaces, name, route, explicit)`` for every named route on ``api``.

    ``namespaces`` is the namespace of the API that registered the route. With
    ``by_mount``, it is the namespace of each API that ``mount()`` copied the
    route through instead, from the outer API to the inner one.
    """
    routes = list(getattr(api, "_routes", []))
    routes += [(None, path, hid, fn) for path, hid, fn in getattr(api, "_websocket_routes", [])]
    for _method, full_path, handler_id, _fn in routes:
        meta = api._handler_meta.get(handler_id) or {}
        name = meta.get("name")
        if not name:
            continue
        chain = meta.get("mount_namespaces", ()) if by_mount else (meta.get("namespace") or "",)
        namespaces = tuple(namespace for namespace in chain if namespace)
        yield namespaces, name, _to_django_route(full_path), bool(meta.get("name_explicit"))


def _group_patterns(api, *, by_mount: bool) -> tuple[dict[tuple[str, ...], list], list, bool]:
    """Group the reverse-only patterns by namespace.

    Returns the groups, the localized patterns of the root namespace, and
    whether any route is localized. The localized patterns of a namespace join
    the include of that namespace, so one namespace has one resolver: Django
    keeps one resolver per instance namespace. The root namespace has no
    include, so its localized patterns go in the root ``i18n_patterns()``.
    """
    # (namespaces, name) -> (route, explicit). Resolve priority/collisions here.
    chosen: dict[tuple[tuple[str, ...], str], tuple[str, bool]] = {}
    for namespaces, name, route, explicit in _iter_named_routes(api, by_mount=by_mount):
        key = (namespaces, name)
        existing = chosen.get(key)
        if existing is None:
            chosen[key] = (route, explicit)
            continue
        prev_route, prev_explicit = existing
        if prev_route == route:
            continue
        if explicit and prev_explicit:
            label = ":".join((*namespaces, name))
            raise ImproperlyConfigured(f"Duplicate route name {label!r} maps to both {prev_route!r} and {route!r}.")
        if explicit and not prev_explicit:
            chosen[key] = (route, True)

    groups: dict[tuple[str, ...], list] = {}
    localized_groups: dict[tuple[str, ...], list] = {}
    prefix = _language_prefix()
    if prefix is not None:
        _register_language_converter()
    for (namespaces, name), (route, _explicit) in chosen.items():
        localized = prefix is not None and _is_localized(route, prefix)
        if not localized:
            groups.setdefault(namespaces, []).append(path(route, _reverse_only_view, name=name))
            continue
        stripped = _strip_language_prefix(route, prefix)
        view = _language_root_view if stripped == "" else _reverse_only_view
        localized_groups.setdefault(namespaces, []).append(path(stripped, view, name=name))
        if stripped == "" and route == f"<{prefix}>":
            # The i18n root only matches "/en/". Add the real "/en" pattern, so
            # resolve() and is_valid_path() agree with the served URL. The
            # pattern needs the language keyword, so reverse() without it
            # still picks the i18n pattern. Both patterns are in one resolver,
            # so the twin does not hide the i18n pattern from reverse().
            # A root registered with a trailing slash (trailing_slash="keep")
            # serves "/en/" only, so it gets no twin.
            twin = path(f"<{_LANGUAGE_CONVERTER}:{prefix}>", _language_root_view, name=name)
            groups.setdefault(namespaces, []).append(twin)
    for namespaces, patterns in localized_groups.items():
        if namespaces:
            # include() refuses i18n_patterns() at the top level of its module,
            # so wrap it in an empty resolver. The namespace stays one resolver.
            localized = URLResolver(RoutePattern(""), i18n_patterns(*patterns, prefix_default_language=True))
            groups.setdefault(namespaces, []).append(localized)
    return groups, localized_groups.get((), []), bool(localized_groups)


def _assemble(groups: dict[tuple[str, ...], list], root_localized: list, localized: bool) -> list:
    """Return the flat groups with the language-prefixed patterns."""
    urlpatterns = _nest(groups)
    if root_localized:
        urlpatterns.extend(i18n_patterns(*root_localized, prefix_default_language=True))
    elif localized:
        # LocaleMiddleware reads the language of the path only when it finds
        # i18n_patterns() at the top level of the root URLconf. The patterns of
        # a namespace are inside its include, so add the language prefix here.
        urlpatterns.extend(i18n_patterns(prefix_default_language=True))
    return urlpatterns


def build_urlpatterns(api, *, by_mount: bool = False) -> list:
    """Build reverse-only ``urlpatterns`` from a (merged) BoltAPI.

    Flat routes reverse by their bare name; routes whose API set a ``namespace``
    are grouped under it and reverse as ``namespace:name``, like a Django
    ``include`` with an ``app_name``. With ``by_mount``, as for ``api.urls``,
    the routes of ``api`` itself are flat, because the include gives the
    namespace of ``api``. A route that ``api`` copied with ``mount()`` goes
    under the namespace of each API that it came through. Identical targets (e.g. several methods on
    one path) are deduped, an explicit name wins over a derived one, and two
    explicit names mapping to different paths are a configuration error.
    """
    return _assemble(*_group_patterns(api, by_mount=by_mount))


def _docs_probe(apis, *, strip_prefix: str = "") -> Any:
    """Return an API with only the OpenAPI routes of the URLconf, or None.

    The first API with an OpenAPI config decides, as in ``runbolt``: a disabled
    config keeps the docs routes out of the project. The routes register on a
    probe, because ``merge_apis()`` can return the served API itself, and its
    docs routes register one time only. The probe gives the paths: the served
    API registers its own docs, with the schema of its own routes.

    ``strip_prefix`` is the prefix of the include of ``django_bolt.urls`` in
    ``ROOT_URLCONF``. The served docs path has that prefix, and the include adds
    it again, so remove it before the patterns are mirrored inside the include.
    """
    from .api import BoltAPI  # noqa: PLC0415 - api imports this module, so the import runs here

    for _api_path, api in apis:
        if api._openapi_config:
            if not api._openapi_config.enabled:
                return None
            config = api._openapi_config
            outer = "/" + strip_prefix.strip("/")
            if strip_prefix:
                if config.path != outer and not config.path.startswith(f"{outer}/"):
                    # The API serves outside the include, so its docs cannot mirror inside it.
                    return None
                config = replace(config, path=config.path[len(outer) :] or "/")
            probe = BoltAPI(openapi_config=config, trailing_slash=api.trailing_slash)
            probe._register_openapi_routes()
            return probe
    return None


def _openapi_patterns(api) -> list:
    """Mirror the registered OpenAPI routes as flat, unnamed patterns.

    Docs routes are absolute paths (``_skip_prefix``), so they stay outside
    ``i18n_patterns()``. Their handler names repeat (every UI plugin handler is
    ``ui_handler``), so the patterns are mirrored by path, not by name.
    """
    config = getattr(api, "_openapi_config", None)
    if config is None or not config.enabled:
        return []
    prefix = config.path.rstrip("/")
    patterns: list = []
    seen: set[str] = set()
    for _method, full_path, _handler_id, _fn in api._routes:
        if prefix and full_path != prefix and not full_path.startswith(f"{prefix}/"):
            continue
        route = _to_django_route(full_path)
        if route in seen:
            continue
        seen.add(route)
        patterns.append(path(route, _reverse_only_view))
    return patterns


def _nest(groups: dict[tuple[str, ...], list]) -> list:
    """Put each group of patterns in one include for each namespace of its key. The empty key is flat."""
    urlpatterns = list(groups.get((), []))
    inner: dict[str, dict[tuple[str, ...], list]] = {}
    for namespaces, patterns in groups.items():
        if namespaces:
            inner.setdefault(namespaces[0], {})[namespaces[1:]] = patterns
    urlpatterns.extend(path("", include((_nest(sub), namespace))) for namespace, sub in inner.items())
    return urlpatterns


class ApiURLConf:
    """The URLconf module of one ``BoltAPI``, as ``api.urls`` gives it.

    Django reads ``urlpatterns`` when it first resolves or reverses a URL, after
    each route of the API is registered. The walk of ``urlconf_mounts`` finds
    the API through this object.
    """

    __slots__ = ("api",)

    def __init__(self, api: BoltAPI) -> None:
        self.api = api

    @property
    def urlpatterns(self) -> list[Any]:
        return build_urlpatterns(self.api, by_mount=True)

    def __repr__(self) -> str:
        return f"<ApiURLConf of {self.api!r}>"


class _RootPatterns(Sequence):
    """The root resolvers, as a sequence.

    ``include()`` refuses a list that has ``i18n_patterns()`` at its top
    level. A project that includes these patterns instead of splicing them
    gets them nested, which ``django_bolt.E002`` reports. The sequence keeps
    that configuration readable, so the check can report it.
    """

    __slots__ = ("_patterns",)

    def __init__(self, patterns: list[Any]) -> None:
        self._patterns = patterns

    def __getitem__(self, index: Any) -> Any:
        return self._patterns[index]

    def __len__(self) -> int:
        return len(self._patterns)


class _LazyPatterns(Sequence):
    """Patterns that load on first use.

    The root URLconf splices these while it imports. It is not complete then,
    so they must not walk it yet: the patterns depend on its ``api.urls``
    mounts. Django reads them after the import. ``owner`` is the URLconf that
    the patterns belong to, for the walk of the root URLconf.
    """

    __slots__ = ("_load", "_owner", "_patterns")

    def __init__(self, load: Callable[[], list[Any]], owner: ReverseOnlyURLConf | None = None) -> None:
        self._load = load
        self._owner = owner
        self._patterns: list[Any] | None = None

    def _resolved(self) -> list[Any]:
        if self._patterns is None:
            self._patterns = list(self._load())
        return self._patterns

    def __getitem__(self, index: Any) -> Any:
        return self._resolved()[index]

    def __iter__(self) -> Iterator[Any]:
        # The iteration of Sequence stops at an IndexError, so it would hide one from the loader.
        yield from self._resolved()

    def __len__(self) -> int:
        return len(self._resolved())

    def __repr__(self) -> str:
        state = "loaded" if self._patterns is not None else "lazy"
        return f"<{type(self).__name__} ({state})>"


class ReverseOnlyURLConf(Sequence):
    """The URLconf in ``django_bolt.urls``: the names of the APIs that no ``api.urls`` mounts.

    ``django_bolt.urls.urlpatterns`` is a list with one include of this object.
    Thus a URLconf can copy that list or join it to another list. Django reads
    the patterns of this object after it imports the whole URLconf, so the
    URLconf can mount an API with ``api.urls`` before or after the include.
    With ``BOLT_LANGUAGE_PREFIX``, ``root_urlpatterns()`` exposes the patterns
    themselves, so that ``i18n_patterns()`` is at the root of the URLconf.

    The object is its own list of patterns. Django reads a ``urlpatterns``
    attribute with a default, and that would hide an ``AttributeError`` of
    autodiscovery as a URLconf with no patterns.
    """

    __slots__ = ("_apis", "_command", "_discovered", "_patterns", "_root", "_served", "_walk")

    def __init__(self, command: Callable[[], Command]) -> None:
        # runbolt's Command finds and merges the APIs. runbolt imports this module, so the class is an argument.
        self._command = command
        self._apis: list[tuple[str, BoltAPI]] | None = None
        self._discovered: list[tuple[str, BoltAPI]] | None = None
        self._patterns: list[Any] | None = None
        self._root: tuple[dict[tuple[str, ...], list], list[Any], bool] | None = None
        self._served: list[tuple[str, BoltAPI]] | None = None
        self._walk: _Walk | None = None

    def apis(self) -> list[tuple[str, BoltAPI]]:
        """Return the APIs that ``runbolt`` finds and that no ``api.urls`` of ``ROOT_URLCONF`` mounts."""
        if self._apis is None:
            discovered = self._command().autodiscover_apis()
            self._walk = _walk_root()
            mounted = {id(api) for api, _chain in self._walk.mounts}
            self._apis = [(label, api) for label, api in discovered if id(api) not in mounted]
            self._discovered = discovered
        return self._apis

    def served(self) -> list[tuple[str, BoltAPI]]:
        """Return the APIs that ``runbolt`` serves, in its order.

        ``runbolt`` selects the docs configuration from this list, so the
        reverse-only docs routes must follow the same selection.
        """
        if self._served is None:
            self.apis()
            try:
                self._served = served_apis(self._discovered or [])
            except ImproperlyConfigured:
                # Django alone accepts a prefix that Bolt cannot serve, and the
                # URLconf must still load for it. runbolt refuses the prefix later.
                self._served = self._discovered or []
        return self._served

    def has_localized_routes(self) -> bool:
        """Whether an API has a named route that starts with the language parameter.

        It reads the APIs before the URLconf moves them, so an API that
        ``api.urls`` mounts counts too, also one that autodiscovery does not
        find: ``django_bolt.E001`` concerns the root i18n configuration.

        Raises:
            ImproperlyConfigured: ``BOLT_LANGUAGE_PREFIX`` is invalid.
        """
        prefix = _language_prefix()
        if prefix is None:
            return False
        self.apis()
        apis = [api for _label, api in self._discovered or []]
        apis.extend(api for api, _chain in (self._walk.mounts if self._walk is not None else ()))
        return any(
            _is_localized(route, prefix)
            for api in apis
            for _namespaces, _name, route, _explicit in _iter_named_routes(api, by_mount=False)
        )

    def include_prefixes(self) -> dict[str, str] | None:
        """Return the prefix of each include of this URLconf in ``ROOT_URLCONF``.

        None means that the URLconf is included at the root only, or not at
        all. A prefix that Bolt cannot serve is left out, as in ``served()``.
        """
        try:
            return _reverse_only_prefixes(_walk_root())
        except ImproperlyConfigured:
            return None

    def forget(self) -> None:
        """Forget the APIs and the patterns. They depend on ``ROOT_URLCONF``."""
        self._apis = None
        self._discovered = None
        self._patterns = None
        self._root = None
        self._served = None
        self._walk = None

    def root_urlpatterns(self) -> list[Any]:
        """Return the patterns to splice into the root URLconf.

        The flat patterns come first, then ``i18n_patterns()``, so Django finds
        the language prefix at the top level. Both load after the root URLconf
        is imported. The language resolver stays also when no route is
        localized: the routes load later, so this module cannot know it at the
        splice, and ``django_bolt.E002`` treats its empty form as no language
        pattern.
        """
        flat = _LazyPatterns(self._flat_patterns, self)
        localized = _LazyPatterns(lambda: self._root_parts()[1])
        return _RootPatterns(
            [
                path("", include(flat)),
                URLResolver(LocalePrefixPattern(prefix_default_language=True), localized),
            ]
        )

    def _flat_patterns(self) -> list[Any]:
        groups, _root_localized, _localized = self._root_parts()
        return [*_nest(groups), *self._docs_patterns()]

    def _docs_patterns(self) -> list[Any]:
        """Mirror the docs routes of the first served API that has an OpenAPI config."""
        docs_api = _docs_probe(self.served(), strip_prefix=self._reverse_only_prefix())
        return [] if docs_api is None else _openapi_patterns(docs_api)

    def _reverse_only_prefix(self) -> str:
        """The first prefix of this include in ``ROOT_URLCONF``: the patterns are inside it."""
        if self._walk is None:
            return ""
        try:
            prefixes = _reverse_only_prefixes(self._walk)
        except ImproperlyConfigured:
            # runbolt refuses the prefix, and served() keeps the paths of the APIs.
            return ""
        return next(iter(prefixes), "") if prefixes else ""

    def _root_parts(self) -> tuple[dict[tuple[str, ...], list], list[Any], bool]:
        if self._root is None:
            apis = self.apis()
            if apis:
                self._root = _group_patterns(self._command().merge_apis(apis), by_mount=False)
            else:
                self._root = ({}, [], False)
        return self._root

    def _load(self) -> list[Any]:
        if self._patterns is None:
            self._patterns = [*_assemble(*self._root_parts()), *self._docs_patterns()]
        return self._patterns

    def __getitem__(self, index: Any) -> Any:
        return self._load()[index]

    def __iter__(self) -> Iterator[Any]:
        # The iteration of Sequence stops at an IndexError, so it would hide one from autodiscovery.
        yield from self._load()

    def __len__(self) -> int:
        return len(self._load())

    def __repr__(self) -> str:
        return f"<ReverseOnlyURLConf of {REVERSE_ONLY_URLCONF}>"


@dataclass(frozen=True, slots=True)
class UrlconfMount:
    """One place where the URLconf mounts a ``BoltAPI``.

    ``prefix`` is the Django route of the include in Bolt syntax, for example
    ``"org/{org}/missions/"``. It is empty at the root. ``namespace`` is the
    chain of instance namespaces above the API and of the API, for example
    ``"outer:inner"``. ``where`` names the URLconf entries of the mount, for the
    messages of the errors.
    """

    api: BoltAPI
    prefix: str
    namespace: str
    where: str = field(default="", compare=False)


class _Walk:
    """What one walk of a URLconf finds.

    The walk only finds the entries. It does not check the prefixes, because
    Django alone does not serve Bolt routes: only ``runbolt`` and the test
    clients refuse a prefix that Bolt cannot serve.
    """

    __slots__ = ("mounts", "reverse_only", "reverse_only_chains")

    def __init__(self) -> None:
        # Each api.urls entry: its API, and the resolvers from the root to the entry.
        self.mounts: list[tuple[BoltAPI, tuple[URLResolver, ...]]] = []
        # The include of django_bolt.urls, and the resolvers from the root to each include of it.
        self.reverse_only: ReverseOnlyURLConf | None = None
        self.reverse_only_chains: list[tuple[URLResolver, ...]] = []


def join_mount_path(prefix: str, route_path: str) -> str:
    """Return the served path of ``route_path`` under ``prefix``.

    Django's ``reverse()`` joins the routes of the includes and the route of
    the pattern as text. Bolt route paths start with a slash, and Django
    routes do not. Thus ``("missions/", "/{id}")`` gives ``"/missions/{id}"``,
    and the root route ``"/"`` under ``"missions/"`` gives ``"/missions/"``.
    """
    return "/" + prefix + route_path.lstrip("/")


def urlconf_mounts(urlconf: str | None = None) -> list[UrlconfMount]:
    """Find each ``BoltAPI`` that ``urlconf`` mounts, in URLconf order.

    ``urlconf`` defaults to ``ROOT_URLCONF``.

    Raises:
        ImproperlyConfigured: A prefix above a mounted API is not a static
            ``path()`` route that ends with a slash, or it has a parameter
            that Bolt cannot serve.
    """
    return _mounts(_walk(urlconf))


def _walk(urlconf: str | None) -> _Walk:
    walk = _Walk()
    _collect(get_resolver(urlconf).url_patterns, (), walk)
    return walk


def _walk_root() -> _Walk:
    """Walk ``ROOT_URLCONF``. A project with no ``ROOT_URLCONF`` mounts nothing."""
    if not settings.configured or not getattr(settings, "ROOT_URLCONF", None):
        return _Walk()
    return _walk(None)


def _collect(patterns: Any, parents: tuple[URLResolver, ...], walk: _Walk) -> None:
    for entry in patterns:
        if not isinstance(entry, URLResolver):
            continue
        chain = (*parents, entry)
        module = entry.urlconf_module
        if isinstance(module, ApiURLConf):
            walk.mounts.append((module.api, chain))
        elif isinstance(module, ReverseOnlyURLConf):
            if walk.reverse_only is None:
                walk.reverse_only = module
            walk.reverse_only_chains.append(chain)
        elif isinstance(module, _LazyPatterns):
            # The patterns load after the root URLconf is imported, and they
            # would walk it again. They mount nothing themselves.
            if module._owner is not None:
                if walk.reverse_only is None:
                    walk.reverse_only = module._owner
                walk.reverse_only_chains.append(chain)
            continue
        else:
            _collect(entry.url_patterns, chain, walk)


def _mounts(walk: _Walk) -> list[UrlconfMount]:
    """Return the ``api.urls`` mounts of ``walk`` with their prefixes. Refuse a prefix that Bolt cannot serve."""
    mounts = []
    for api, chain in walk.mounts:
        namespace = ":".join(resolver.namespace for resolver in chain if resolver.namespace)
        where = f"The URLconf mounts a BoltAPI at {_describe(chain, 'api.urls')}."
        mounts.append(UrlconfMount(api, _bolt_prefix(chain, where, refuse_kwargs=True), namespace, where))
    return mounts


def _entry(pattern: Any, target: str) -> str:
    """One URLconf entry as the URLconf writes it, for example ``path('org/', include(...))``."""
    if isinstance(pattern, LocalePrefixPattern):
        return f"i18n_patterns({target})"
    if isinstance(pattern, RoutePattern):
        return f"path({str(pattern)!r}, {target})"
    if isinstance(pattern, RegexPattern):
        return f"re_path({str(pattern)!r}, {target})"
    return f"{type(pattern).__name__}({str(pattern)!r}, {target})"


def _describe(chain: tuple[URLResolver, ...], target: str) -> str:
    """Name the URLconf entries of ``chain``, for example ``path('org/', include(...)) > path('', api.urls)``."""
    if not chain:
        return target
    *outer, last = chain
    return " > ".join([*(_entry(resolver.pattern, "include(...)") for resolver in outer), _entry(last.pattern, target)])


def _is_empty(pattern: Any) -> bool:
    """Whether ``pattern`` adds nothing to the path: ``path("")``, ``re_path("")`` or ``re_path("^")``."""
    if isinstance(pattern, RoutePattern):
        return str(pattern) == ""
    return isinstance(pattern, RegexPattern) and str(pattern) in ("", "^")


def _bolt_prefix(chain: tuple[URLResolver, ...], where: str, *, refuse_kwargs: bool) -> str:
    """Return the prefix of the resolvers in ``chain`` in Bolt path syntax.

    ``refuse_kwargs`` refuses the keyword arguments of an include. A Bolt handler does not receive them.
    """
    routes: list[str] = []
    parts: list[str] = []
    for resolver in chain:
        pattern = resolver.pattern
        if refuse_kwargs and resolver.default_kwargs:
            raise ImproperlyConfigured(
                f"{where} The include gives the keyword arguments {sorted(resolver.default_kwargs)!r}. "
                "A Bolt handler does not receive them. Remove them from the include."
            )
        if isinstance(pattern, LocalePrefixPattern):
            raise ImproperlyConfigured(
                f"{where} The prefix of i18n_patterns() changes with the language, and Bolt serves "
                "routes at static paths. Move the entry out of i18n_patterns()."
            )
        if _is_empty(pattern):
            continue
        if not isinstance(pattern, RoutePattern):
            raise ImproperlyConfigured(
                f"{where} Bolt serves routes at static paths, so it cannot use the prefix {str(pattern)!r}. "
                "Use path() with a static prefix, not re_path()."
            )
        if isinstance(pattern._route, Promise):
            raise ImproperlyConfigured(
                f"{where} The prefix {str(pattern)!r} is translated. Bolt serves routes at static paths. "
                "Use a prefix that is not translated."
            )
        routes.append(str(pattern))
        parts.append(_bolt_route(str(pattern), pattern, where))
    prefix = "".join(parts)
    if prefix and not prefix.endswith("/"):
        raise ImproperlyConfigured(
            f"{where} End the prefix with a slash, for example {''.join(routes) + '/'!r}. "
            "Django joins the prefix and the route paths as text."
        )
    if prefix.startswith("/") or "//" in prefix:
        raise ImproperlyConfigured(
            f"{where} The prefix gives an empty path segment. "
            "Start each route of the include without a slash, and end it with one slash."
        )
    repeated = _repeated_parameter(prefix)
    if repeated is not None:
        raise ImproperlyConfigured(
            f"{where} The prefix has the parameter {repeated!r} two times. Give each parameter of a path its own name."
        )
    return prefix


def _repeated_parameter(bolt_path: str) -> str | None:
    """The first parameter name that ``bolt_path`` has two times, or None."""
    seen: set[str] = set()
    for match in _PARAM_RE.finditer(bolt_path):
        if match.group(1) in seen:
            return match.group(1)
        seen.add(match.group(1))
    return None


def _bolt_route(route: str, pattern: RoutePattern, where: str) -> str:
    """Convert one Django route to Bolt syntax: ``org/<str:org>/`` becomes ``org/{org}/``."""
    if "{" in route or "}" in route:
        raise ImproperlyConfigured(
            f"{where} Bolt reads braces in a path as a parameter. Remove the braces from the prefix {route!r}."
        )

    def convert(match: re.Match[str]) -> str:
        name = match.group("parameter")
        # StringConverter matches one segment that is not empty, as a Bolt parameter does.
        if type(pattern.converters[name]) is not StringConverter:
            raise ImproperlyConfigured(
                f"{where} Bolt cannot check the converter of {match.group(0)!r} in the prefix. "
                f"Use <str:{name}>, and check the value in the handler."
            )
        return "{" + name + "}"

    bolt_route = _ROUTE_PARAMETER.sub(convert, route)
    for segment in bolt_route.split("/"):
        if segment.count("{") > 1:
            raise ImproperlyConfigured(
                f"{where} The Bolt router allows one parameter in a path segment, and {segment!r} has more. "
                "Put each parameter in its own segment."
            )
    return bolt_route


# A prefix with the sentence that names its URLconf entry, for the messages of the errors.
_Prefixes = dict[str, str]


def _prefixes_by_api(walk: _Walk) -> dict[int, tuple[BoltAPI, _Prefixes]]:
    """Group the prefixes of the ``api.urls`` mounts by API, in URLconf order."""
    grouped: dict[int, tuple[BoltAPI, _Prefixes]] = {}
    for mount in _mounts(walk):
        # One prefix in two namespaces reverses two ways, but serves one time.
        grouped.setdefault(id(mount.api), (mount.api, {}))[1].setdefault(mount.prefix, mount.where)
    return grouped


def _reverse_only_prefixes(walk: _Walk) -> _Prefixes | None:
    """The prefixes of ``django_bolt.urls``, or None when its APIs serve at their own paths."""
    prefixes: _Prefixes = {}
    for chain in walk.reverse_only_chains:
        # The last entry of the chain is in django_bolt.urls itself, so the message names its parents.
        where = f"The URLconf includes {REVERSE_ONLY_URLCONF} at {_describe(chain[:-1], _INCLUDE_REVERSE_ONLY)}."
        # Bolt ignored the keyword arguments of this include before, so it does not refuse them.
        prefixes.setdefault(_bolt_prefix(chain, where, refuse_kwargs=False), where)
    return None if set(prefixes) <= {""} else prefixes


def _serve(api: BoltAPI, prefixes: _Prefixes) -> BoltAPI:
    # A mount at the root serves the paths of the API itself.
    if set(prefixes) == {""}:
        return api
    for prefix, where in prefixes.items():
        _refuse_unservable(api, prefix, where)
    return api._served_at(list(prefixes))


def _refuse_unservable(api: BoltAPI, prefix: str, where: str) -> None:
    """Refuse an endpoint of ``api`` that Bolt cannot serve under ``prefix``. ``where`` names the URLconf entry."""
    if "{" not in prefix:
        return
    if api._asgi_mounts or api._mcp_mounts:
        raise ImproperlyConfigured(
            f"{where} The prefix {prefix!r} has a path parameter. Bolt serves an ASGI mount, a Django mount "
            "and an MCP server at a static path, and the API has one. Mount the API under a prefix "
            "without a parameter, or move the mount to an API at a static prefix."
        )
    paths = [route[1] for route in (*api._routes, *api._native_routes)]
    paths.extend(ws_path for ws_path, _handler_id, _handler in api._websocket_routes)
    for route_path in paths:
        served = join_mount_path(prefix, route_path)
        repeated = _repeated_parameter(served)
        if repeated is not None:
            raise ImproperlyConfigured(
                f"{where} The path {served!r} has the parameter {repeated!r} two times. "
                "Give the parameter of the prefix another name."
            )


def served_api(api: BoltAPI) -> BoltAPI:
    """Return the API that serves the routes of ``api`` as ``runbolt`` does.

    It is an API that serves the routes of ``api`` under each prefix of its
    ``api.urls`` mounts. When no ``api.urls`` mounts ``api`` and
    ``django_bolt.urls`` names it, it serves under the prefixes of that include.
    Otherwise it is ``api``.

    Raises:
        ImproperlyConfigured: ``ROOT_URLCONF`` has a prefix that Bolt cannot
            serve above an ``api.urls`` or above ``django_bolt.urls``.
    """
    walk = _walk_root()
    entry = _prefixes_by_api(walk).get(id(api))
    moved = _reverse_only_prefixes(walk)
    if entry is not None:
        return _serve(api, entry[1])
    # Autodiscovery runs only when django_bolt.urls has a prefix, to know if it names the API.
    if (
        moved is not None
        and walk.reverse_only is not None
        and any(named is api for _label, named in walk.reverse_only.apis())
    ):
        return _serve(api, moved)
    return api


def served_apis(apis: list[tuple[str, BoltAPI]]) -> list[tuple[str, BoltAPI]]:
    """Return ``(label, api)`` for each API that ``runbolt`` serves.

    ``apis`` are the APIs that autodiscovery found. An API that an
    ``api.urls`` of ``ROOT_URLCONF`` mounts serves under its prefixes only, also
    when autodiscovery found it. The other APIs are the APIs that
    ``django_bolt.urls`` names, so they serve under the prefixes of its include.
    The mounted APIs that autodiscovery did not find come last, in URLconf order.

    Raises:
        ImproperlyConfigured: ``ROOT_URLCONF`` has a prefix that Bolt cannot
            serve above an ``api.urls`` or above ``django_bolt.urls``.
    """
    walk = _walk_root()
    grouped = _prefixes_by_api(walk)
    moved = _reverse_only_prefixes(walk)
    served = []
    for label, api in apis:
        entry = grouped.pop(id(api), None)
        if entry is not None:
            served.append((label, _serve(api, entry[1])))
        elif moved is not None:
            served.append((label, _serve(api, moved)))
        else:
            served.append((label, api))
    for api, prefixes in grouped.values():
        served.append((f"path({next(iter(prefixes))!r}, api.urls)", _serve(api, prefixes)))
    return served
