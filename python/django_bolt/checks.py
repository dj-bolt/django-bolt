"""Django system checks for django-bolt settings."""

from __future__ import annotations

from django.conf import settings
from django.conf.urls.i18n import is_language_prefix_patterns_used
from django.core.checks import Error, Warning, register
from django.urls import URLResolver, get_resolver
from django.urls.resolvers import LocalePrefixPattern


def _contains_bolt_patterns(resolver: URLResolver, seen: set[int]) -> bool:
    """Whether ``resolver`` leads to the reverse-only patterns of ``django_bolt.urls``."""
    from django_bolt._urlconf import (  # noqa: PLC0415 - checks run after the app is ready
        ReverseOnlyURLConf,
        _language_root_view,
        _LazyPatterns,
        _reverse_only_view,
    )

    if id(resolver) in seen:
        return False
    seen.add(id(resolver))
    if isinstance(resolver.urlconf_module, (ReverseOnlyURLConf, _LazyPatterns)):
        return True
    for entry in resolver.url_patterns:
        if isinstance(entry, URLResolver):
            if _contains_bolt_patterns(entry, seen):
                return True
        elif getattr(entry, "callback", None) in (_language_root_view, _reverse_only_view):
            return True
    return False


def _bolt_patterns(patterns) -> bool:
    """Whether ``patterns`` contains the reverse-only patterns of ``django_bolt.urls``."""
    seen: set[int] = set()
    return any(isinstance(pattern, URLResolver) and _contains_bolt_patterns(pattern, seen) for pattern in patterns)


def _bolt_language_patterns_at_root(patterns) -> bool:
    """Whether a top-level ``i18n_patterns()`` resolver leads to Bolt patterns."""
    seen: set[int] = set()
    for pattern in patterns:
        if (
            isinstance(pattern, URLResolver)
            and isinstance(pattern.pattern, LocalePrefixPattern)
            and _contains_bolt_patterns(pattern, seen)
        ):
            return True
    return False


@register()
def language_prefix_check(app_configs, **kwargs):
    """Report BOLT_LANGUAGE_PREFIX without the root language-prefix patterns.

    Django finds ``i18n_patterns()`` only at the top level of the root URLconf.
    An include of ``django_bolt.urls`` hides it, so ``LocaleMiddleware`` does
    not read the language of the path. A URLconf that wraps the Bolt patterns
    in ``i18n_patterns(prefix_default_language=False)`` serves the default
    language at paths that Bolt cannot match, because Bolt routes always
    contain the language segment. That error needs a localized Bolt route:
    without one, the setting does not change any served path.
    """
    if getattr(settings, "BOLT_LANGUAGE_PREFIX", None) is None:
        return []
    try:
        from django_bolt.urls import _patterns  # noqa: PLC0415 - urls imports runbolt

        localized = _patterns.has_localized_routes()
        root_patterns = get_resolver(settings.ROOT_URLCONF).url_patterns
        used, prefix_default_language = is_language_prefix_patterns_used(settings.ROOT_URLCONF)
        present = _bolt_patterns(root_patterns)
        at_root = _bolt_language_patterns_at_root(root_patterns)
    except Exception:  # noqa: BLE001 - a broken URLconf or setting is reported by Django's own check
        return []
    if localized and present and not at_root:
        return [
            Error(
                "BOLT_LANGUAGE_PREFIX needs django_bolt.urls.urlpatterns in the root URLconf.",
                hint=(
                    "Add them at the root with urlpatterns = [*django_bolt.urls.urlpatterns, ...], "
                    "not with include(). Django finds i18n_patterns() only at the top level of the root URLconf."
                ),
                id="django_bolt.E002",
            )
        ]
    if used and not prefix_default_language and localized:
        return [
            Error(
                "BOLT_LANGUAGE_PREFIX needs i18n_patterns(prefix_default_language=True).",
                hint=(
                    "Bolt routes always contain the language segment. Set "
                    "prefix_default_language=True, or unset BOLT_LANGUAGE_PREFIX."
                ),
                id="django_bolt.E001",
            )
        ]
    return []


@register()
def multiple_includes_check(app_configs, **kwargs):
    """Warn when django_bolt.urls is included at more than one prefix.

    The docs patterns are one shared set, so they mirror under every include.
    Bolt serves the OpenAPI docs under the first prefix only.
    """
    try:
        from django_bolt.urls import _patterns  # noqa: PLC0415 - urls imports runbolt

        prefixes = _patterns.include_prefixes()
    except Exception:  # noqa: BLE001 - a broken URLconf is reported by Django's own check
        return []
    if prefixes is None or len(prefixes) < 2:
        return []
    return [
        Warning(
            "django_bolt.urls is included at more than one prefix.",
            hint=(
                "Bolt serves the OpenAPI docs under the first prefix only, but the docs paths are "
                "mirrored under each prefix. Include django_bolt.urls once, or accept the extra docs paths."
            ),
            id="django_bolt.W001",
        )
    ]
