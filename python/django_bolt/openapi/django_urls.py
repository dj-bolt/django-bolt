"""Best-effort OpenAPI discovery for Django URL patterns."""

from __future__ import annotations

import inspect
import itertools
import logging
import re
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from django.conf import settings as django_settings
from django.urls import URLPattern, URLResolver, get_resolver
from django.urls.converters import (
    IntConverter,
    SlugConverter,
    StringConverter,
    UUIDConverter,
)
from django.urls.resolvers import LocalePrefixPattern, RegexPattern, RoutePattern
from django.utils import translation
from django.views.generic import View

from .._urlconf import ApiURLConf, ReverseOnlyURLConf
from .spec import OpenAPIResponse, Operation, Parameter, RequestBody, Schema

if TYPE_CHECKING:
    from .config import OpenAPIConfig

__all__ = ("DjangoOperation", "discover_django_operations", "encode_route_path")


_METHOD_ORDER = ("get", "post", "put", "patch", "delete", "head", "options")
_BODY_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_UNKNOWN_INPUTS_NOTE = (
    "Query, header, cookie and body inputs, and response schemas, are not described by the Django URLconf. "
    "Django middleware, decorators and permissions decide access control, which the URLconf does not describe."
)
_UNKNOWN_BODY_NOTE = "Request body fields are not described by the Django URLconf."
_CONVERTER = re.compile(r"<(?:(?P<converter>[^:>]+):)?(?P<name>[^>]+)>")
_NAMED_GROUP_START = re.compile(r"\(\?P<(?P<name>[^>]+)>")
# The characters of a regex that are a literal path character as they are.
# A metacharacter such as "." or "+" is not one.
_LITERAL_REGEX_CHARS = frozenset("-_/~ %:@&=,")
logger = logging.getLogger(__name__)

# One regex can have many path forms from its alternations. A pattern that has
# more than this is skipped instead of expanding without a bound.
_MAX_REGEX_OPTIONS = 64
# A URLconf that expands past this many entries is not documented: a duplicated
# include grows exponentially, and a bounded failure is safer than a stall.
_MAX_WALKED_PATTERNS = 10_000


class _WalkLimit(Exception):
    """The URLconf expanded past ``_MAX_WALKED_PATTERNS``."""


@dataclass(frozen=True)
class DjangoOperation:
    """One operation discovered from a Django URL pattern."""

    method: str
    path: str
    operation: Operation
    # ``path`` in the form that a client sends: the URLconf suffix is encoded,
    # but a registered mount prefix stays as it was configured.
    wire_path: str = ""


@dataclass(frozen=True)
class _Route:
    """A callback plus the path facts discovered for it."""

    path: str
    callback: Any
    url_name: str | None
    namespace: str | None
    parameters: tuple[Parameter, ...]
    # The regex source of each parameter, by name, for the mount fix.
    parameter_patterns: tuple[tuple[str, str], ...] = ()


def _join_path(base: str, part: str) -> str:
    """Join URL parts without losing a trailing slash."""
    if not base:
        return "/" + part.lstrip("/")
    if not part:
        return base
    return base.rstrip("/") + "/" + part.lstrip("/")


def encode_route_path(path: str) -> str:
    """Encode a registered path while preserving template and existing escapes."""
    return quote(path, safe="/{}!$&'()*+,;=:@%")


def _wire_path(path: str) -> str:
    """Encode decoded Django path text, preserving path parameters."""
    return quote(path, safe="/{}!$&'()*+,;=:@")


def _path_under_prefix(path: str, prefix: str) -> bool:
    """Return whether a resolver path belongs to an ASGI mount prefix."""
    if prefix == "/":
        return True
    normalized = prefix.rstrip("/")
    return path == normalized or path.startswith(normalized + "/")


def _top_level_alternatives(expression: str) -> list[str]:
    """Split a regex on its top-level ``|`` operators."""
    alternatives: list[str] = []
    start = 0
    depth = 0
    index = 0
    while index < len(expression):
        char = expression[index]
        if char == "\\":
            index += 2
            continue
        if char == "[":
            end = _class_end(expression, index)
            index = len(expression) if end is None else end + 1
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            depth = max(depth - 1, 0)
        elif char == "|" and depth == 0:
            alternatives.append(expression[start:index])
            start = index + 1
        index += 1
    alternatives.append(expression[start:])
    return alternatives


def _schema_for_converter(converter: Any) -> Schema:
    """Return the inline schema for a Django path converter.

    The type of the converter decides, not the name in the route text: a
    project can register its own converter under a built-in name.
    """
    kind = type(converter)
    if kind is IntConverter:
        # IntConverter matches "[0-9]+": a non-negative integer.
        return Schema(type="integer", minimum=0)
    if kind is UUIDConverter:
        return Schema(type="string", format="uuid")
    if kind is SlugConverter:
        return Schema(type="string", pattern="[-a-zA-Z0-9_]+")
    if kind is StringConverter:
        return Schema(type="string", pattern="[^/]+")
    # A custom converter has its own semantics: only the type is sure.
    return Schema(type="string")


def _parameter(name: str, schema: Schema) -> Parameter:
    """Build a required path parameter."""
    return Parameter(name=name, param_in="path", required=True, schema=schema)


def _class_end(fragment: str, index: int) -> int | None:
    """Return the index of the ``]`` that closes the class at ``index``, or None.

    A ``]`` right after ``[`` or ``[^`` is a member, and ``\\]`` is escaped:
    the first raw ``]`` is not always the end.
    """
    cursor = index + 1
    if cursor < len(fragment) and fragment[cursor] == "^":
        cursor += 1
    if cursor < len(fragment) and fragment[cursor] == "]":
        cursor += 1
    while cursor < len(fragment):
        char = fragment[cursor]
        if char == "\\":
            cursor += 2
            continue
        if char == "]":
            return cursor
        cursor += 1
    return None


def _named_group_end(expression: str, start: int) -> int | None:
    """Return the index after the ``)`` that closes the group at ``start``."""
    depth = 0
    index = start
    while index < len(expression):
        char = expression[index]
        if char == "\\":
            index += 2
            continue
        if char == "[":
            end = _class_end(expression, index)
            if end is None:
                return None
            index = end + 1
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return index + 1
        index += 1
    return None


def _hex_escape(fragment: str, index: int) -> tuple[str | None, int]:
    """Read a ``\\x``, ``\\u`` or ``\\U`` escape at ``index``. None when malformed."""
    size = {"x": 2, "u": 4, "U": 8}[fragment[index + 1]]
    digits = fragment[index + 2 : index + 2 + size]
    next_index = index + 2 + len(digits)
    if len(digits) != size:
        return None, next_index
    try:
        return chr(int(digits, 16)), next_index
    except ValueError:
        return None, next_index


def _named_escape(fragment: str, index: int) -> tuple[str | None, int]:
    """Read a ``\\N{NAME}`` escape at ``index``. None when it names no character."""
    if index + 2 >= len(fragment) or fragment[index + 2] != "{":
        return None, index + 2
    end = fragment.find("}", index + 3)
    if end == -1:
        return None, index + 2
    try:
        return unicodedata.lookup(fragment[index + 3 : end]), end + 1
    except KeyError:
        return None, end + 1


def _class_can_match_slash(body: str, *, negated: bool) -> bool:
    """Check a complete character class using Python's public regex API."""
    expression = "[" + ("^" if negated else "") + body + "]"
    try:
        return re.fullmatch(expression, "/") is not None
    except re.error:
        return True


def _has_anchor(expression: str) -> bool:
    """Whether a regex fragment has an unescaped start or end anchor."""
    index = 0
    while index < len(expression):
        char = expression[index]
        if char == "\\":
            if index + 1 < len(expression) and expression[index + 1] in ("A", "Z"):
                return True
            index += 2
            continue
        if char == "[":
            end = _class_end(expression, index)
            if end is None:
                return True
            index = end + 1
            continue
        if char in "^$":
            return True
        index += 1
    return False


def _can_match_slash(fragment: str) -> bool:
    """Whether a regex fragment can match a slash. True when unsure.

    An OpenAPI path parameter is one segment, so a parameter that spans
    segments would describe a different URL.
    """
    index = 0
    while index < len(fragment):
        char = fragment[index]
        if char == "\\":
            if index + 1 >= len(fragment):
                return True
            escaped = fragment[index + 1]
            if escaped in ("x", "u", "U"):
                value, index = _hex_escape(fragment, index)
                if value is None or value == "/":
                    return True
                continue
            if escaped.isdigit():
                # A backreference or an octal escape: the caller cannot be sure.
                return True
            if escaped == "N":
                value, index = _named_escape(fragment, index)
                if value is None or value == "/":
                    return True
                continue
            if escaped in ("S", "D", "W", "/"):
                return True
            index += 2
            continue
        if char == ".":
            return True
        if char == "[":
            end = _class_end(fragment, index)
            if end is None:
                return True
            body = fragment[index + 1 : end]
            negated = body.startswith("^")
            if _class_can_match_slash(body[1:] if negated else body, negated=negated):
                return True
            index = end + 1
            continue
        if char == "/":
            return True
        index += 1
    return False


def _combine_options(
    left: list[tuple[str, tuple[Parameter, ...]]],
    right: list[tuple[str, tuple[Parameter, ...]]],
) -> list[tuple[str, tuple[Parameter, ...]]] | None:
    """Concatenate two sets of path fragments, or None when they explode."""
    if len(left) * len(right) > _MAX_REGEX_OPTIONS:
        return None
    return [
        (left_text + right_text, (*left_parameters, *right_parameters))
        for left_text, left_parameters in left
        for right_text, right_parameters in right
    ]


def _regex_to_openapi(expression: str) -> list[tuple[str, tuple[Parameter, ...]]] | None:
    """Convert a simple Django regex to every OpenAPI path form, or None.

    A named group is a path parameter when its expression matches one segment.
    A literal is a plain character, or an escaped punctuation character. A
    group and an alternation give one option per path. Any other regex
    construct has no OpenAPI path form, so the caller skips the pattern.
    """
    options: list[tuple[str, tuple[Parameter, ...]]] = []
    for alternative in _top_level_alternatives(expression):
        converted = _regex_sequence(alternative)
        if converted is None:
            return None
        options.extend(converted)
        if len(options) > _MAX_REGEX_OPTIONS:
            return None
    return _dedupe_options(options)


def _dedupe_options(
    options: list[tuple[str, tuple[Parameter, ...]]],
) -> list[tuple[str, tuple[Parameter, ...]]] | None:
    """Drop repeated path forms, or None when one repeats with other parameters."""
    unique: dict[str, tuple[Parameter, ...]] = {}
    for text, parameters in options:
        existing = unique.get(text)
        if existing is None:
            unique[text] = parameters
        elif existing != parameters:
            # The same path with different parameters: one OpenAPI path
            # cannot state both, so the caller skips the pattern.
            return None
    return list(unique.items())


def _regex_sequence(expression: str) -> list[tuple[str, tuple[Parameter, ...]]] | None:
    """Convert one alternative: each piece multiplies the possible paths."""
    options: list[tuple[str, tuple[Parameter, ...]]] = [("", ())]
    index = 0
    while index < len(expression):
        group = _NAMED_GROUP_START.match(expression, index)
        if group is not None:
            end = _named_group_end(expression, index)
            if end is None:
                return None
            inner = expression[group.end() : end - 1]
            try:
                empty = re.fullmatch(inner, "") is not None
            except re.error:
                return None
            if (
                empty
                or _can_match_slash(inner)
                or _NAMED_GROUP_START.search(inner)
                or _has_anchor(inner)
                or re.search(r"\(\?(?!:)", inner)
            ):
                # The parameter can span segments, holds a second named group
                # that Django also passes, or is anchored: the fragment alone
                # can match a value that the full expression rejects.
                # None of these is one path parameter.
                return None
            name = group.group("name")
            piece = [("{" + name + "}", (_parameter(name, Schema(type="string")),))]
            index = end
        elif expression.startswith("(?:", index) or (
            expression[index] == "(" and not expression.startswith("(?", index)
        ):
            # A plain or non-capturing group: its inner expression is part of
            # the path, so its options multiply with the rest.
            inner_start = index + 3 if expression.startswith("(?:", index) else index + 1
            end = _named_group_end(expression, index)
            if end is None:
                return None
            piece = _regex_to_openapi(expression[inner_start : end - 1])
            if piece is None:
                return None
            index = end
            if index < len(expression) and expression[index] == "?":
                piece = [*piece, ("", ())]
                index += 1
        elif expression.startswith("(?", index):
            # A lookaround, a flag, or a group form that changes the match.
            return None
        elif expression[index] == "\\":
            if index + 1 >= len(expression) or expression[index + 1].isalnum():
                # \d and \w are a class of characters, not a literal.
                return None
            if expression[index + 1] in "{}":
                # A literal brace would read as a path parameter in OpenAPI.
                return None
            piece = [(expression[index + 1], ())]
            index += 2
        else:
            char = expression[index]
            if not char.isalnum() and char not in _LITERAL_REGEX_CHARS:
                return None
            piece = [(char, ())]
            index += 1
            if char == "/" and expression[index:] == "?":
                piece.append(("", ()))
                index += 1
        combined = _combine_options(options, piece)
        if combined is None:
            return None
        options = combined
    return options


def _parameter_patterns(pattern: Any) -> tuple[tuple[str, str], ...]:
    """Return the regex source of each parameter of a pattern, by name."""
    result: list[tuple[str, str]] = []
    if isinstance(pattern, RoutePattern):
        route = str(getattr(pattern, "_route", None) or pattern)
        for match in _CONVERTER.finditer(route):
            converter = pattern.converters.get(match.group("name"))
            if converter is not None and getattr(converter, "regex", None) is not None:
                result.append((match.group("name"), converter.regex))
        return tuple(result)
    if isinstance(pattern, RegexPattern):
        expression = pattern.regex.pattern
        index = 0
        in_class = False
        while index < len(expression):
            char = expression[index]
            if char == "\\":
                index += 2
                continue
            if in_class:
                if char == "]":
                    in_class = False
                index += 1
                continue
            if char == "[":
                in_class = True
                index += 1
                continue
            group = _NAMED_GROUP_START.match(expression, index)
            if group is not None:
                end = _named_group_end(expression, index)
                if end is None:
                    break
                result.append((group.group("name"), expression[group.end() : end - 1]))
                index = end
                continue
            index += 1
    if isinstance(pattern, LocalePrefixPattern):
        # The mount fix can align a static mount segment with the locale.
        languages = _language_codes(getattr(pattern, "prefix_default_language", True))
        if languages:
            return (("locale", "|".join(re.escape(code) for code in languages)),)
    return tuple(result)


def _is_bolt_urlconf(resolver: URLResolver) -> bool:
    """Whether a resolver holds Bolt's reverse-only entries, not Django views."""
    return isinstance(resolver.urlconf_module, (ApiURLConf, ReverseOnlyURLConf))


def _matches_whole_path(expression: str) -> bool:
    """Whether Django matches an endpoint expression against the whole path.

    Django full-matches only an expression that ends with ``$``. It searches
    every other expression, so a trailing ``\\Z`` is the whole path only with
    a leading ``^``.
    """
    if expression.endswith("$"):
        return True
    return expression.endswith(r"\Z") and expression.startswith("^")


def _language_codes(prefix_default_language: bool = True) -> list[str]:
    """The language prefixes that ``i18n_patterns()`` can serve, in settings order."""
    languages = [code for code, _name in (getattr(django_settings, "LANGUAGES", None) or ())]
    if not languages:
        languages = [getattr(django_settings, "LANGUAGE_CODE", "en")]
    if not prefix_default_language:
        # The default language is served without a prefix, and a prefixed form
        # of it does not resolve.
        default = getattr(django_settings, "LANGUAGE_CODE", "en")
        languages = [code for code in languages if code != default]
    return languages


def _pattern_to_openapi(pattern: Any, *, resolver: bool = False) -> list[tuple[str, tuple[Parameter, ...]]] | None:
    """Convert a Django URL pattern to its OpenAPI path fragments.

    Each fragment comes with its parameters. None means that the pattern has
    no OpenAPI path form. ``resolver`` is an ``include()``: its fragment is
    followed by the fragments of its children. A regex include with
    alternatives is skipped, because each branch would need its own walk.
    """
    if isinstance(pattern, RoutePattern):
        # A RoutePattern keeps a lazy route as it was given, so convert it.
        route = str(getattr(pattern, "_route", None) or pattern)
        if "{" in _CONVERTER.sub("", route) or "}" in _CONVERTER.sub("", route):
            # A literal brace would read as a path parameter in OpenAPI.
            return None
        parameters: list[Parameter] = []

        def replace(match: re.Match[str]) -> str:
            name = match.group("name")
            converter = pattern.converters.get(name)
            parameters.append(_parameter(name, _schema_for_converter(converter)))
            return "{" + name + "}"

        for match in _CONVERTER.finditer(route):
            converter = pattern.converters.get(match.group("name"))
            if converter is not None and _can_match_slash(converter.regex):
                # The path converter spans segments, which an OpenAPI path
                # parameter cannot express.
                return None

        return [(_CONVERTER.sub(replace, route), tuple(parameters))]

    if isinstance(pattern, RegexPattern):
        # Flags can change the literal path language in ways the template cannot express.
        if pattern.regex.flags & ~re.UNICODE:
            return None
        expression = pattern.regex.pattern
        # "$" and "\Z" both anchor the end of an expression.
        anchored_end = expression.endswith("$") or expression.endswith(r"\Z")
        if resolver:
            # An include must match from the start, and it must not end the
            # path, because its children continue it.
            if expression and (not expression.startswith("^") or anchored_end):
                return None
            converted = _regex_to_openapi(expression.removeprefix("^"))
            if converted is None or len(converted) != 1:
                # An include with alternatives would need one walk per branch.
                return None
            return converted
        if pattern._is_endpoint and not _matches_whole_path(expression):
            # Django matches an endpoint regex with search() unless it is
            # anchored at the end, so an unanchored one matches a prefix, not
            # one exact path.
            return None
        options: list[tuple[str, tuple[Parameter, ...]]] = []
        for alternative in _top_level_alternatives(expression):
            alternative = alternative.removeprefix("^")
            if alternative.endswith("$"):
                alternative = alternative.removesuffix("$")
            elif alternative.endswith(r"\Z"):
                # Django searches a \Z expression (it full-matches only a "$"
                # one). The documented path is still served: an unanchored
                # branch only misses routes that a mount prefix prunes.
                alternative = alternative.removesuffix(r"\Z")
            converted = _regex_to_openapi(alternative)
            if converted is None:
                return None
            options.extend(converted)
            if len(options) > _MAX_REGEX_OPTIONS:
                return None
        return _dedupe_options(options)

    if resolver and isinstance(pattern, LocalePrefixPattern):
        # i18n_patterns() adds the active language as a path prefix. Discovery
        # states it as a parameter with the configured languages.
        prefix_default_language = getattr(pattern, "prefix_default_language", True)
        languages = _language_codes(prefix_default_language)
        options: list[tuple[str, tuple[Parameter, ...]]] = [] if prefix_default_language else [("", ())]
        if languages:
            parameter = Parameter(
                name="locale",
                param_in="path",
                required=True,
                schema=Schema(type="string", enum=languages),
                description="The language prefix that i18n_patterns() adds.",
            )
            options.insert(0, ("{locale}/", (parameter,)))
        return options

    # A custom pattern has no OpenAPI path form that we can state: the caller
    # skips it with a diagnostic.
    return None


def _namespace(resolver: URLResolver, parent: str | None) -> str | None:
    """Combine nested resolver namespaces."""
    part = resolver.namespace or resolver.app_name
    if not part:
        return parent
    return f"{parent}:{part}" if parent else str(part)


def _dedupe_parameters(parameters: list[Parameter]) -> tuple[Parameter, ...] | None:
    """Keep one definition of each path parameter, or None when a name repeats.

    Django gives the view the innermost value of a name that nested resolvers
    capture twice, and a client fills one OpenAPI parameter for both segments.
    Thus even two equal schemas do not describe the route.
    """
    names: set[str] = set()
    result: list[Parameter] = []
    for parameter in parameters:
        if parameter.name in names:
            return None
        names.add(parameter.name)
        result.append(parameter)
    return tuple(result)


_PARAMETER = re.compile(r"\{[^}]+\}")


def _repeats_ambiguously(expression: str) -> bool:
    """Whether a regex fragment repeats a group that can match in several ways.

    A quantifier or an alternation inside a repeated group backtracks
    exponentially on some inputs, so discovery refuses to run the fragment.
    This is a rough guard, and conservative in the safe direction.
    """
    stack: list[bool] = []
    ambiguous = False
    index = 0
    while index < len(expression):
        char = expression[index]
        if char == "\\":
            index += 2
            continue
        if char == "[":
            end = _class_end(expression, index)
            index = len(expression) if end is None else end + 1
            continue
        if char == "(":
            stack.append(ambiguous)
            ambiguous = False
        elif char == ")":
            inner = ambiguous
            ambiguous = stack.pop() if stack else False
            following = expression[index + 1 : index + 2]
            if inner and following in ("+", "*", "{"):
                return True
            ambiguous = ambiguous or inner
        elif char == "?" and index > 0 and expression[index - 1] == "(":
            # A group extension such as (?:...) or (?P<name>...), not a quantifier.
            pass
        elif char in "|+*?{":
            ambiguous = True
        index += 1
    return False


def _segment_pattern(segment: str, patterns: dict[str, str]) -> str | None:
    """Return a full-match regex of one path segment, with its named groups."""
    parts: list[str] = []
    index = 0
    for match in _PARAMETER.finditer(segment):
        parts.append(re.escape(segment[index : match.start()]))
        name = match.group(0)[1:-1]
        pattern = patterns.get(name)
        if pattern is None or _repeats_ambiguously(pattern):
            return None
        parts.append(f"(?P<{name}>{pattern})")
        index = match.end()
    parts.append(re.escape(segment[index:]))
    return "".join(parts)


def _fix_mount_prefix(route: _Route, prefix: str, diagnostics: set[str]) -> _Route | None:
    """Fill leading placeholders with the mount segments that the request has.

    With ``clear_root_path``, Django sees the mount prefix in the path, so a
    pattern like ``<slug:tenant>/status/`` serves ``/plugins/status/``. The
    fixed parameter is not part of the documented path. None means that the
    mount prefix cannot be aligned with this route.

    Only the converter regex is matched, never ``to_python()``: schema
    generation must not run application code.
    """
    mount_segments = [segment for segment in prefix.split("/") if segment]
    if not mount_segments:
        return None

    patterns = dict(route.parameter_patterns)
    path = route.path
    index = 1 if path.startswith("/") else 0
    parameter_names = {parameter.name for parameter in route.parameters}
    fixed_names: set[str] = set()
    expressions: list[str] = []
    texts: list[str] = []
    for mount_segment in mount_segments:
        if index >= len(path):
            return None
        end = path.find("/", index)
        if end == -1:
            segment = path[index:]
            index = len(path)
        else:
            segment = path[index:end]
            index = end + 1
        expression = re.escape(segment) if "{" not in segment else _segment_pattern(segment, patterns)
        if expression is None:
            diagnostics.add(
                f"could not document the Django URL pattern {route.path!r}: "
                "a leading parameter has no expression that can be matched safely against the mount prefix"
            )
            return None
        expressions.append(expression)
        texts.append(mount_segment)
        try:
            # Match the whole consumed part, so a backreference to a group of
            # an earlier segment still has its group.
            match = re.fullmatch("/".join(expressions), "/".join(texts))
        except re.error as exc:
            logger.warning("Could not fix the mount prefix of Django URL pattern %r: %s", route.path, exc)
            diagnostics.add(f"could not fix the mount prefix of the Django URL pattern {route.path!r}: {exc}")
            return None
        if match is None:
            # The mount segment does not satisfy the converter.
            return None
        # A converter regex can have named groups of its own: they are not
        # path parameters of the route, so they do not remove one.
        fixed_names.update(name for name in match.groupdict() if name in parameter_names)

    rest = path[index:]
    fixed_path = prefix.rstrip("/")
    if rest:
        fixed_path += "/" + rest
    elif path.endswith("/") and fixed_path != "/":
        fixed_path += "/"

    return replace(
        route,
        path=fixed_path,
        parameters=tuple(p for p in route.parameters if p.name not in fixed_names),
    )


def _is_under_any(path: str, prefixes: tuple[str, ...], *, complete: bool = True) -> bool:
    """Whether ``path`` is under one of ``prefixes``, by whole path segments.

    ``complete`` says that no child continues ``path``. A path that stops in
    the middle of a segment is not under a prefix that it only starts.
    """
    normalized_path = path.rstrip("/") or "/"
    for prefix in prefixes:
        normalized = prefix.rstrip("/") or "/"
        if normalized == "/" or normalized_path.startswith(normalized + "/"):
            return True
        if (complete or path.endswith("/")) and normalized_path == normalized:
            return True
    return False


def _iter_routes(
    resolver: URLResolver,
    diagnostics: set[str],
    *,
    skipped: set[str],
    excluded: tuple[str, ...] = (),
) -> Iterator[_Route]:
    """Walk Django's resolver tree without executing views or converters."""
    count = itertools.count()

    def walk(
        current: URLResolver,
        base: str,
        namespace: str | None,
        parameters: tuple[Parameter, ...],
        patterns: tuple[tuple[str, str], ...],
        ancestors: tuple[int, ...],
    ) -> Iterator[_Route]:
        for entry in current.url_patterns:
            if next(count) >= _MAX_WALKED_PATTERNS:
                raise _WalkLimit(_MAX_WALKED_PATTERNS)
            nested = isinstance(entry, URLResolver)
            if nested and id(entry) in ancestors:
                diagnostics.add(f"Recursive Django URL include: {entry.pattern}")
                continue
            if nested and _is_bolt_urlconf(entry):
                continue
            options = _pattern_to_openapi(entry.pattern, resolver=nested)
            if options is None:
                skipped.add(f"Unsupported Django URL pattern {str(entry.pattern)!r}: it has no OpenAPI path form")
                continue
            for fragment, local_parameters in options:
                path = base + fragment
                if _is_under_any(path, excluded, complete=not nested):
                    continue
                combined = _dedupe_parameters([*parameters, *local_parameters])
                if combined is None:
                    skipped.add(f"Repeated parameter in Django URL pattern {entry.pattern!s}")
                    continue
                local_patterns = (*patterns, *_parameter_patterns(entry.pattern))
                if nested:
                    yield from walk(
                        entry, path, _namespace(entry, namespace), combined, local_patterns, (*ancestors, id(entry))
                    )
                elif isinstance(entry, URLPattern):
                    yield _Route(
                        path, entry.callback, entry.name, namespace, combined, parameter_patterns=local_patterns
                    )

    yield from walk(resolver, "/", None, (), (), (id(resolver),))


def _closure_methods(callback: Any) -> tuple[str, ...] | None:
    """Read the intersection of the methods that ``require_http_methods`` allows.

    Only its ``request_method_list`` closure counts: another decorator can
    capture a list of methods and still forward every request. None means that
    no restriction was found. An empty tuple means that the restrictions
    exclude each other, and the view answers every method with 405.
    """
    method_names = {method.upper() for method in _METHOD_ORDER}
    allowed: set[str] | None = None
    seen: set[int] = set()
    current = callback
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        code = getattr(current, "__code__", None)
        cells = getattr(current, "__closure__", None) or ()
        if code is not None:
            for name, cell in zip(code.co_freevars, cells, strict=False):
                if name != "request_method_list":
                    continue
                try:
                    value = cell.cell_contents
                except ValueError:
                    continue
                if not isinstance(value, (list, tuple, set, frozenset)):
                    continue
                # Django compares the request method token exactly, so a
                # lower-case or unknown entry allows nothing. An empty
                # intersection stays a restriction: the view answers 405.
                captured = {method for method in value if isinstance(method, str) and method in method_names}
                allowed = captured if allowed is None else allowed & captured
        current = getattr(current, "__wrapped__", None)
    if allowed is None:
        return None
    return tuple(method.upper() for method in _METHOD_ORDER if method.upper() in allowed)


def _class_methods(view_class: type, initkwargs: dict[str, Any] | None = None) -> tuple[str, ...]:
    """Return the methods that Django dispatches for a class-based view.

    ``initkwargs`` are the ``as_view()`` arguments, which override the class
    attributes without constructing the view.
    """
    allowed = (initkwargs or {}).get("http_method_names")
    if allowed is None:
        allowed = getattr(view_class, "http_method_names", None)
    if allowed is None:
        allowed = View.http_method_names

    methods: list[str] = []
    for method in _METHOD_ORDER:
        # Django compares the lower-case request token with the names as
        # supplied, so ["GET"] allows no method.
        if method not in allowed:
            continue
        if method == "options":
            # View.options handles OPTIONS for every class.
            methods.append("OPTIONS")
            continue
        if method == "head":
            # View.as_view() gives head the get handler when the class has no head.
            if callable(getattr(view_class, "head", None)) or callable(getattr(view_class, "get", None)):
                methods.append("HEAD")
            continue
        method_view = getattr(view_class, method, None)
        if callable(method_view) and method_view is not getattr(View, method, None):
            methods.append(method.upper())
    return tuple(methods)


def _view_methods(callback: Any) -> tuple[str, ...]:
    """Infer supported methods from Django and DRF callback metadata.

    An undecorated function has no reliable method metadata. Omit it.
    """
    supported = {method.upper() for method in _METHOD_ORDER}
    actions = getattr(callback, "actions", None)
    if isinstance(actions, dict):
        view_class = getattr(callback, "cls", None)
        if not isinstance(view_class, type) or any(
            not isinstance(action, str) or not callable(getattr(view_class, action, None))
            for action in actions.values()
        ):
            return ()
        allowed = getattr(view_class, "http_method_names", View.http_method_names)
        return tuple(method.upper() for method in _METHOD_ORDER if method in actions and method in allowed)

    view_class = getattr(callback, "view_class", None) or getattr(callback, "cls", None)
    class_methods = None
    if isinstance(view_class, type):
        class_methods = set(_class_methods(view_class, getattr(callback, "view_initkwargs", None)))
    restrictions = []
    allowed = getattr(callback, "allowed_methods", None)
    if isinstance(allowed, (list, tuple, set, frozenset)):
        restrictions.append({str(method).upper() for method in allowed} & supported)
    closure_methods = _closure_methods(callback)
    if closure_methods is not None:
        restrictions.append(set(closure_methods))
    if class_methods is not None:
        restrictions.append(class_methods)
    if not restrictions:
        return ()
    methods = set.intersection(*restrictions)
    return tuple(method.upper() for method in _METHOD_ORDER if method.upper() in methods)


def _doc_parts(route: _Route, config: OpenAPIConfig) -> tuple[str | None, str | None]:
    """Read summary and description from a Django view docstring."""
    if not config.use_handler_docstrings:
        return None, None

    view_class = getattr(route.callback, "view_class", None)
    candidates = []
    if view_class is not None:
        doc = getattr(view_class, "__doc__", None)
        if doc and doc is not View.__doc__:
            candidates.append(doc)
    doc = getattr(route.callback, "__doc__", None)
    if doc:
        candidates.append(doc)

    for candidate in candidates:
        cleaned = inspect.cleandoc(candidate)
        if not cleaned:
            continue
        lines = cleaned.split("\n", 1)
        description = lines[1].strip() if len(lines) > 1 else None
        return lines[0], description

    return None, None


def _fallback_summary(route: _Route) -> str:
    """Build a readable summary from a URL name or callback name."""
    name = route.url_name or getattr(route.callback, "__qualname__", None) or getattr(route.callback, "__name__", None)
    if not name:
        name = route.path.strip("/") or "endpoint"
    words = [word for word in re.split(r"[^A-Za-z0-9]+", name) if word]
    if not words:
        return "Django endpoint"
    return " ".join(word[:1].upper() + word[1:] for word in words)


def _slug(value: str) -> str:
    """Turn a name into a stable operation ID fragment."""
    return re.sub(r"[^0-9A-Za-z]+", "_", value).strip("_").lower()


def _operation_id(route: _Route, method: str) -> str:
    """Build a unique operation ID for a discovered Django operation."""
    callback_name = getattr(route.callback, "__qualname__", None) or getattr(route.callback, "__name__", None)
    if route.url_name:
        identity = route.url_name
    elif callback_name:
        identity = f"{callback_name}_{_slug(route.path)}"
    else:
        identity = _slug(route.path)
    parts = [route.namespace, method.lower(), identity] if route.namespace else [method.lower(), identity]
    return _slug("_".join(part for part in parts if part))


def _operation(route: _Route, method: str, config: OpenAPIConfig) -> Operation:
    """Build a conservative OpenAPI operation for a Django callback."""
    summary, description = _doc_parts(route, config)
    if summary is None:
        summary = _fallback_summary(route)
    description = f"{description}\n\n{_UNKNOWN_INPUTS_NOTE}" if description else _UNKNOWN_INPUTS_NOTE
    if config.security:
        # The operation has no security field, so OpenAPI applies the root
        # requirement to it: say so rather than let the marker imply otherwise.
        description += (
            "\n\nThe document-level security requirement still applies to this operation. "
            "The URLconf does not describe the view's access control, so it cannot confirm it."
        )

    request_body = None
    if method in _BODY_METHODS:
        request_body = RequestBody(description=_UNKNOWN_BODY_NOTE, content={})

    return Operation(
        summary=summary,
        description=description,
        parameters=list(route.parameters) or None,
        request_body=request_body,
        # The view decides the status and the body, and the URLconf does not
        # describe them. "default" covers each status that is not listed.
        responses={
            "default": OpenAPIResponse(
                description="The response of the mounted Django view. The URLconf does not describe its status or body."
            )
        },
        tags=[route.namespace] if route.namespace else None,
        operation_id=_operation_id(route, method),
        extensions={
            "django-openapi-unknown-inputs": True,
            "django-openapi-auth-unknown": True,
        },
    )


def discover_django_operations(
    *,
    prefix: str,
    clear_root_path: bool,
    config: OpenAPIConfig,
    diagnostics: set[str],
    skipped: set[str] | None = None,
    urlconf: Any | None = None,
) -> list[DjangoOperation]:
    """Discover operations from Django URL patterns mounted at ``prefix``.

    ``diagnostics`` collects contradictions: a path is documented that Django
    cannot serve, or two operations disagree. ``skipped`` collects patterns
    that have no OpenAPI form. Strict mode raises for the first set only, so a
    best-effort mount stays usable. When ``skipped`` is None, both go to
    ``diagnostics``. ``urlconf`` defaults to ``settings.ROOT_URLCONF``.
    """
    return _discover_django_operations(
        prefix=prefix,
        clear_root_path=clear_root_path,
        config=config,
        diagnostics=diagnostics,
        skipped=skipped,
        urlconf=urlconf,
    )


def _discover_django_operations(
    *,
    prefix: str,
    clear_root_path: bool,
    config: OpenAPIConfig,
    diagnostics: set[str],
    skipped: set[str] | None = None,
    urlconf: Any | None = None,
    unhandled: list[tuple[str, str]] | None = None,
) -> list[DjangoOperation]:
    """Discover operations and optionally collect paths without method metadata."""
    unsupported = diagnostics if skipped is None else skipped

    if prefix != "/":
        # One slash form, as mount_django() registers it: a direct caller can
        # pass a trailing slash, which would not slice the wire path.
        prefix = prefix.rstrip("/") or "/"
    # Django's ASGIHandler uses FORCE_SCRIPT_NAME instead of root_path, so the
    # mount prefix is already in the URLconf path then.
    clear = clear_root_path or bool(getattr(django_settings, "FORCE_SCRIPT_NAME", None))
    # The mount wrapper gives Django the mount prefix exactly as configured,
    # followed by the decoded subpath. A URLconf that the mount serves thus
    # starts with that configured prefix, not with a decoded form of it.
    mount = prefix
    excluded = (config.path, *config.exclude_paths)
    result: list[DjangoOperation] = []
    seen_paths: set[str] = set()
    # LocalePrefixPattern matches the active language. Pin the default one so
    # the document does not depend on the language of the docs request. A
    # prefixed form stays unverified: each language needs its own resolution.
    previous_language = translation.get_language()
    translation.activate(getattr(django_settings, "LANGUAGE_CODE", "en"))
    try:
        target = urlconf if urlconf is not None else getattr(django_settings, "ROOT_URLCONF", None)
        if (
            isinstance(target, tuple)
            and len(target) == 3
            and all(part is None or isinstance(part, str) for part in target[1:])
        ):
            # An include()-style value, such as admin.site.urls:
            # (urlconf_module, app_name, namespace).
            target = target[0]
        if isinstance(target, (list, tuple)):
            # get_resolver() caches by argument, and it wraps a resolver that
            # is already a root: build the root resolver directly for a list.
            resolver = URLResolver(RegexPattern(r"^/"), target)
        else:
            resolver = get_resolver(target)
        if clear or mount == "/":
            local_excluded = excluded
        else:
            # The resolver sees paths relative to the mount.
            local_excluded = tuple(
                "/" if _path_under_prefix(mount, item.rstrip("/") or "/") else item[len(mount) :]
                for item in excluded
                if _path_under_prefix(mount, item.rstrip("/") or "/")
                or _path_under_prefix(item.rstrip("/") or "/", mount)
            )
        routes = _iter_routes(resolver, diagnostics, skipped=unsupported, excluded=local_excluded)
        for route in routes:
            if clear and not _path_under_prefix(route.path, mount):
                fixed = _fix_mount_prefix(route, mount, unsupported)
                if fixed is None:
                    continue
                route = fixed
            public_path = route.path if clear else _join_path(prefix, route.path)
            if clear and mount != "/" and public_path == mount:
                continue
            if clear:
                base = "" if mount == "/" else mount
                wire_path = base + _wire_path(public_path[len(base) :])
            else:
                wire_path = _join_path(prefix, _wire_path(route.path))
            if _is_under_any(public_path, excluded) or _is_under_any(wire_path, excluded):
                continue
            # Django resolves the first matching pattern independently of method.
            if public_path in seen_paths:
                continue
            seen_paths.add(public_path)
            methods = _view_methods(route.callback)
            if not methods and unhandled is not None:
                unhandled.append((public_path, wire_path))
            for method in methods:
                result.append(DjangoOperation(method, public_path, _operation(route, method, config), wire_path))
    except _WalkLimit as exc:
        # A size cap is not a contradiction: strict mode does not raise for it.
        unsupported.add(
            f"stopped documenting the Django URL patterns mounted at {prefix}: "
            f"the URLconf expands past {exc.args[0]} patterns"
        )
        return []
    except Exception as exc:  # pragma: no cover - depends on project URLconf
        diagnostics.add(f"could not inspect Django URL patterns mounted at {prefix}: {exc}")
        logger.warning("Could not inspect Django URL patterns mounted at %s: %s", prefix, exc, exc_info=True)
        return []
    finally:
        if previous_language is None:
            translation.deactivate_all()
        else:
            translation.activate(previous_language)

    return result
