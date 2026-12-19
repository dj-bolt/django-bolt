"""Reverse-only URLconf for the Bolt routes that the URLconf does not mount.

Bolt routes live in the Rust matchit router, not in Django's URLconf, so
Django's ``reverse()`` can't see them. Include this module in your project's
``ROOT_URLCONF`` to register a reverse-only entry for every named Bolt route::

    # urls.py
    from django.urls import include, path

    urlpatterns = [
        path("", include("django_bolt.urls")),
        ...
    ]

With that in place, ``django.urls.reverse``/``reverse_lazy`` and the ``{% url %}``
template tag resolve Bolt route names natively -- converters, namespaces,
``args``/``kwargs`` and ``query``/``fragment`` all come from Django's own
resolver. Bolt serves these paths in Rust. If Django calls a registered
reverse-only view, it raises ``Http404``.

Namespaces are opt-in, like Django's ``app_name``: pass ``namespace=`` to a
``BoltAPI`` and its routes reverse as ``reverse("<namespace>:<name>")``.

An API that the URLconf mounts with ``path("prefix/", api.urls)`` gets its
names from that mount, so this module leaves it out. An include of this
module under a prefix, such as ``path("api/", include("django_bolt.urls"))``,
moves the routes that it names under that prefix, so that ``reverse()``
gives the served paths.

``urlpatterns`` is a list with one include. Django reads the patterns in it
after it imports the whole URLconf, because the patterns depend on the
``api.urls`` mounts of the URLconf. With ``BOLT_LANGUAGE_PREFIX``, its top
level is the flat patterns and ``i18n_patterns()``, so that unpacking it puts
the language prefix at the root, where Django finds it. Those patterns load
after the URLconf is imported too.

Language prefixes
-----------------
Set ``BOLT_LANGUAGE_PREFIX`` to the name of the Bolt path parameter that starts
a localized route. For example, ``"lang"`` matches ``/{lang}/items``::

    # settings.py
    BOLT_LANGUAGE_PREFIX = "lang"

This module then removes that first segment from each localized route, and it
registers the route in ``i18n_patterns()`` with the default language prefixed.
The other routes stay unchanged. Django's ``reverse()``, ``translate_url()``
and ``LocaleMiddleware`` then see the language-prefixed structure that Bolt
serves. This setting needs ``USE_I18N = True``.

Django allows ``i18n_patterns()`` only in the root URLconf. With this setting,
add the patterns at the root and do not use ``include()``::

    # urls.py
    from django_bolt.urls import urlpatterns as bolt_urlpatterns

    urlpatterns = [*bolt_urlpatterns, ...]

``reverse()`` in this module delegates to ``django.urls.reverse``. It also
accepts route kwargs directly, so ``reverse("item-detail", item_id=...)`` works
like ``reverse("item-detail", kwargs={"item_id": ...})``. For the bare language
root it removes the trailing slash that ``i18n_patterns()`` adds when Bolt
serves the slash-less root, so the home route reverses to ``"/en"``. The other
routes keep the trailing slash of their registered path, which comes from
``BoltAPI(trailing_slash=...)``. ``reverse_lazy()`` and ``translate_url()`` are
also exported, with the same language-root correction.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit, urlunsplit

from django.conf import settings
from django.core.signals import setting_changed
from django.dispatch import receiver
from django.urls import NoReverseMatch, Resolver404, get_script_prefix, path, resolve
from django.urls import reverse as _django_reverse
from django.urls import translate_url as _django_translate_url
from django.utils import translation
from django.utils.functional import lazy
from django.utils.translation import get_language

from django_bolt._urlconf import ReverseOnlyURLConf, _language_root_view, build_urlpatterns
from django_bolt.management.commands.runbolt import Command as _Runbolt

__all__ = ["build_urlpatterns", "reverse", "reverse_lazy", "translate_url", "urlpatterns"]  # noqa: F822 - urlpatterns is a module __getattr__

_patterns = ReverseOnlyURLConf(_Runbolt)


def __getattr__(name: str):
    """The patterns, with ``i18n_patterns()`` at the root when a language prefix is set.

    Django finds the language-prefix configuration only in the root URLconf,
    and it refuses ``i18n_patterns()`` in an include. Thus a project with
    ``BOLT_LANGUAGE_PREFIX`` unpacks the root patterns into its root URLconf.
    Otherwise this attribute is a list with one include, so a project can
    include this module.
    """
    if name == "urlpatterns":
        if settings.configured and getattr(settings, "BOLT_LANGUAGE_PREFIX", None) is not None:
            return _patterns.root_urlpatterns()
        return [path("", (_patterns, None, None))]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _language_root_match(path: str, language: str, urlconf=None):
    """The match of ``path`` when it is a language root, or None."""
    script = get_script_prefix().rstrip("/")
    route = path[len(script) :] if script and path.startswith(script) else path
    # LocalePrefixPattern reads the active language, so resolve in ``language``.
    try:
        with translation.override(language):
            match = resolve(route, urlconf=urlconf)
    except Resolver404:
        return None
    return match if match.func is _language_root_view else None


def _is_language_root(
    path: str, language: str | None = None, urlconf=None, viewname: str | None = None, current_app=None
) -> bool:
    """Whether ``path`` is the slash-terminated root of a language of the Bolt patterns.

    ``viewname``, when given, is the name that was reversed. A language root has
    a slash-less twin with the same name, so that twin must reverse to ``path``
    without its slash. The path must also resolve to a language root: an
    ordinary route with the same name and path keeps its slash. Without a name,
    the slash-less form must resolve to a language root too. ``current_app``
    selects the namespace instance, as in ``django.urls.reverse``.
    """
    prefix = getattr(settings, "BOLT_LANGUAGE_PREFIX", None)
    if prefix is None:
        return False
    language = language or get_language() or settings.LANGUAGE_CODE
    if not path.endswith(f"/{language}/"):
        return False
    match = _language_root_match(path, language, urlconf)
    if match is None:
        return False
    if isinstance(viewname, str):
        return _has_language_root_twin(viewname, prefix, language, path, match.kwargs, urlconf, current_app)
    return _language_root_match(path.rstrip("/"), language, urlconf) is not None


def _has_language_root_twin(
    viewname: str,
    prefix: str,
    language: str,
    path: str,
    route_kwargs: dict,
    urlconf=None,
    current_app=None,
) -> bool:
    """Whether ``viewname`` has a slash-less pattern at the root of ``language``.

    ``route_kwargs`` are the arguments that the URL already captured, such as a
    mount parameter. The twin needs them too.
    """
    try:
        url = _django_reverse(
            viewname, kwargs={**route_kwargs, prefix: language}, urlconf=urlconf, current_app=current_app
        )
    except NoReverseMatch:
        return False
    return url == path.rstrip("/")


def _strip_language_root_slash(
    url: str, language: str | None = None, urlconf=None, viewname: str | None = None, current_app=None
) -> str:
    """Drop the slash that ``i18n_patterns()`` adds to the bare language root.

    The prefix of ``i18n_patterns()`` ends with a slash, so the empty route
    reverses to ``"/en/"``. Bolt serves the root as ``"/en"``, unless the API
    appends a trailing slash. Only a route that resolves to the Bolt language
    root is corrected: an ordinary Django route at ``"/en/"`` keeps its slash.
    ``viewname`` limits the correction to the reversed name, so an ordinary
    route at the same path does not lose its slash either. ``current_app``
    selects the namespace instance, as in ``django.urls.reverse``.
    """
    if getattr(settings, "BOLT_LANGUAGE_PREFIX", None) is None:
        return url
    scheme, netloc, path, query, fragment = urlsplit(url)
    if _is_language_root(path, language, urlconf, viewname, current_app):
        path = path.rstrip("/")
    return urlunsplit((scheme, netloc, path, query, fragment))


def reverse(
    viewname,
    urlconf=None,
    args=None,
    kwargs=None,
    current_app=None,
    query=None,
    fragment=None,
    **route_kwargs,
) -> str:
    """Reverse ``viewname`` and correct the trailing slash of the language root.

    Has the signature of ``django.urls.reverse``. Every other keyword argument
    becomes a route keyword argument: ``reverse("item", item_id=1)`` is
    ``reverse("item", kwargs={"item_id": 1})``.
    """
    if kwargs is not None and route_kwargs:
        raise TypeError("reverse() got multiple values for 'kwargs'")
    if route_kwargs:
        kwargs = route_kwargs
    url = _django_reverse(
        viewname,
        urlconf=urlconf,
        args=args,
        kwargs=kwargs,
        current_app=current_app,
        query=query,
        fragment=fragment,
    )
    return _strip_language_root_slash(
        url, urlconf=urlconf, viewname=viewname, current_app=current_app
    )


# The lazy form of ``reverse``, like ``django.urls.reverse_lazy``.
reverse_lazy = lazy(reverse, str)


def translate_url(url: str, lang_code: str) -> str:
    """Translate the language prefix of ``url`` to ``lang_code``.

    Like ``django.urls.translate_url``, but the bare language root also works.
    Django cannot resolve the root without its trailing slash, so this function
    adds the slash before the call and removes it from the result. Like
    Django's function, it resolves ``url`` in the active language. A script
    prefix in ``url`` is handled as ``reverse()`` handles it.
    """
    parsed = urlsplit(url)
    script = get_script_prefix().rstrip("/")
    has_script = bool(script) and parsed.path.startswith(script)
    path = parsed.path[len(script) :] if has_script else parsed.path
    source = path if path.endswith("/") else f"{path}/"
    relative = urlunsplit((parsed.scheme, parsed.netloc, path, parsed.query, parsed.fragment))
    if not _is_language_root(source):
        translated = _django_translate_url(relative, lang_code)
        if translated == relative and has_script:
            # Django could not translate it: keep the input, script prefix included.
            return url
        return translated
    provisional = urlunsplit((parsed.scheme, parsed.netloc, source, parsed.query, parsed.fragment))
    translated = _django_translate_url(provisional, lang_code)
    if translated == provisional and not _is_language_root(provisional, lang_code):
        # Django returns the provisional URL when it cannot resolve it: keep the input.
        # An identity translation is a success, and the root correction applies to it.
        return url
    return _strip_language_root_slash(translated, lang_code)


# The settings that the cached patterns depend on.
_PATTERN_SETTINGS = frozenset({"ROOT_URLCONF", "BOLT_LANGUAGE_PREFIX", "BOLT_API", "USE_I18N"})


@receiver(setting_changed)
def _forget_patterns(*, setting: str, **kwargs: Any) -> None:
    """Forget the patterns when a setting that they depend on changes.

    A URLconf that already spliced the patterns keeps its own list until Django
    imports it again, as for every setting that a URLconf reads at import time.
    """
    if setting in _PATTERN_SETTINGS:
        _patterns.forget()
