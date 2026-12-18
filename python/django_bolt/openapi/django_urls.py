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

from django.conf import settings as django_settings
from django.urls import Resolver404, URLPattern, URLResolver, get_resolver
from django.urls.converters import (
    IntConverter,
    PathConverter,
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


_METHOD_ORDER = ("get", "post", "put", "patch", "delete", "head", "options", "trace")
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
# A control escape and the character that it stands for.
_CONTROL_ESCAPES = {
    "a": "\a",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "v": "\v",
}

logger = logging.getLogger(__name__)

# One regex can have many path forms from its alternations. A pattern that has
# more than this is skipped instead of expanding without a bound.
_MAX_REGEX_OPTIONS = 64
# The built-in converters are pure functions of the path. A witness URL may
# resolve through them; a custom converter is application code.
_BUILTIN_CONVERTERS = frozenset({StringConverter, IntConverter, SlugConverter, UUIDConverter, PathConverter})
# A witness search tries this many value combinations for one path template:
# all of them when the product is small, otherwise the likely ones.
_MAX_WITNESS_ATTEMPTS = 16
# Values that satisfy most converter and group expressions, in a stable order.
_WITNESS_SAMPLES = (
    "x",
    "1",
    "0",
    "abc",
    "abc-123",
    "2024-01-01",
    "123e4567-e89b-12d3-a456-426614174000",
    # Last, because an empty value is valid only for an optional expression.
    "",
)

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
    # The compiled patterns from the root resolver to this pattern, in order.
    # A concrete URL of the route matches each of them in turn.
    chain: tuple[Any, ...] = ()
    # The regex source of each parameter, by name, for the mount fix.
    parameter_patterns: tuple[tuple[str, str], ...] = ()
    # The Django converter of each RoutePattern parameter, by name. A custom
    # converter is application code, so discovery never resolves a URL with it.
    parameter_converters: tuple[tuple[str, Any], ...] = ()
    # The depth-first position of the pattern, for the ownership check.
    order: int = 0


def _chain_matches(chain: tuple[Any, ...], path: str) -> bool:
    """Whether each pattern of the resolver chain matches the path in turn.

    It models Django's traversal: each level searches the remaining path and
    keeps the rest. A False is definitive; a True is not, because an earlier
    sibling pattern can still win.
    """
    remaining = path
    for regex in chain:
        match = regex.search(remaining)
        if match is None:
            return False
        remaining = remaining[match.end() :]
    return True


def _join_path(base: str, part: str) -> str:
    """Join URL parts without losing a trailing slash."""
    if not base:
        return "/" + part.lstrip("/")
    if not part:
        return base
    return base.rstrip("/") + "/" + part.lstrip("/")


# The characters that a URL path holds with no escape (RFC 3986 pchar). The
# "/" between segments and the "%" of an escape are not here. This is the set
# that the Rust router uses (crates/bolt-core/src/router.rs).
_PLAIN_PATH_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-._~!$&'()*+,;=:@")
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")


def _hex_digit(char: str) -> int | None:
    if char not in _HEX_DIGITS:
        return None
    return int(char, 16)


def _escape_byte(text: str) -> int | None:
    """The byte of the ``%XX`` escape at the start of ``text``, if there is one."""
    if not text.startswith("%") or len(text) < 3:
        return None
    high = _hex_digit(text[1])
    low = _hex_digit(text[2])
    if high is None or low is None:
        return None
    return (high << 4) | low


def _push_path_byte(out: list[str], byte: int) -> None:
    """Write one byte in the form that the router compares."""
    char = chr(byte)
    if char in _PLAIN_PATH_CHARS:
        out.append(char)
    else:
        out.append(f"%{byte:02X}")


def encode_route_path(path: str) -> str:
    """Return a route path in the form that the router compares.

    A template ``{param}`` stays as it is: the router turns it into a matcher.
    """
    if all(char in _PLAIN_PATH_CHARS or char in "/{}" for char in path):
        return path
    out: list[str] = []
    in_parameter = False
    index = 0
    while index < len(path):
        char = path[index]
        if char == "{":
            in_parameter = True
        elif char == "}":
            in_parameter = False
        elif char == "%" and not in_parameter:
            escape = _escape_byte(path[index:])
            _push_path_byte(out, escape if escape is not None else ord("%"))
            index += 3 if escape is not None else 1
            continue
        elif not in_parameter and char != "/" and char not in _PLAIN_PATH_CHARS:
            for byte in char.encode("utf-8"):
                _push_path_byte(out, byte)
            index += 1
            continue
        out.append(char)
        index += 1
    return "".join(out)


def _encode_decoded_path(out: list[str], text: str) -> None:
    """Write decoded URLconf text in wire form. A literal ``%`` becomes ``%25``."""
    for char in text:
        if char == "/":
            out.append("/")
        else:
            for byte in char.encode("utf-8"):
                _push_path_byte(out, byte)


def _wire_path(path: str) -> str:
    """Encode a decoded URLconf path as a client sends it on the wire.

    Django matches the percent-decoded path, while the Bolt router matches the
    normalized wire path. A placeholder stays: it stands for any value.
    """
    out: list[str] = []
    index = 0
    for match in re.finditer(r"\{[^}]+\}", path):
        _encode_decoded_path(out, path[index : match.start()])
        out.append(match.group(0))
        index = match.end()
    _encode_decoded_path(out, path[index:])
    return "".join(out)


def _path_under_prefix(path: str, prefix: str) -> bool:
    """Return whether a resolver path belongs to an ASGI mount prefix."""
    if prefix == "/":
        return True
    normalized = prefix.rstrip("/")
    return path == normalized or path.startswith(normalized + "/")


def _may_extend_to(path: str, prefix: str) -> bool:
    """Whether ``path`` or a path below it can be under ``prefix``."""
    normalized = prefix.rstrip("/")
    if not path.endswith("/"):
        # Mid-segment: a child can complete it, so compare the raw text.
        return path.startswith(normalized) or normalized.startswith(path)
    path = path.rstrip("/")
    return path == normalized or path.startswith(normalized + "/") or normalized.startswith(path + "/")


def _may_be_under(path: str, prefix: str) -> bool:
    """Whether ``path`` or a path below it can be under ``prefix``.

    Only the text before the first placeholder is fixed: a placeholder can
    match anything, but it cannot change an earlier segment. A path that stops
    in the middle of a segment can be completed by an include, so only the raw
    text can rule it out.
    """
    if prefix == "/" or path in ("", "/"):
        return True
    head = path.partition("{")[0]
    if not head:
        return True
    return _may_extend_to(head, prefix)


def _quantifier_min(expression: str, index: int) -> tuple[int, int] | None:
    """Return the minimum repeat count of the quantifier at ``index``, and its end."""
    char = expression[index]
    if char in "?*":
        return 0, index + 1
    if char == "+":
        return 1, index + 1
    if char != "{":
        return None
    end = expression.find("}", index + 1)
    if end == -1:
        return None
    lower, _, upper = expression[index + 1 : end].partition(",")
    if not lower and not upper:
        # "a{,}" is not a quantifier that we know.
        return None
    # Python reads "a{,3}" as "a{0,3}".
    lower = lower or "0"
    if not lower.isascii() or not lower.isdigit() or (upper and (not upper.isascii() or not upper.isdigit())):
        return None
    return int(lower), end + 1


def _literal_prefix(expression: str) -> str:
    """Return the literal text that every match of a regex starts with.

    A quantifier ends the guaranteed text: ``x?`` and ``x*`` can omit the atom,
    and ``x+`` repeats it, so a later literal is not at a fixed place.
    """
    output: list[str] = []
    atom_start: int | None = None
    index = 0
    while index < len(expression):
        char = expression[index]
        if char == "\\":
            if index + 1 >= len(expression) or expression[index + 1].isalnum():
                break
            atom_start = len(output)
            output.append(expression[index + 1])
            index += 2
            continue
        if char.isalnum() or char in _LITERAL_REGEX_CHARS:
            atom_start = len(output)
            output.append(char)
            index += 1
            continue
        quantifier = _quantifier_min(expression, index)
        if quantifier is None:
            break
        minimum, index = quantifier
        if minimum == 0 and atom_start is not None:
            # The atom can be absent, so nothing after it is at a fixed place.
            del output[atom_start:]
        # One repeat may be sure, but a later literal is not directly after it.
        break
    return "".join(output)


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


def _literal_starts(pattern: Any) -> tuple[str, ...]:
    """Return the literal text at the start of each alternative of a pattern.

    Django searches an unanchored expression, so it can match anywhere: its
    prefix is unknown. Only ``^`` (or a ``$`` endpoint, which Django matches
    with ``fullmatch``) guarantees a start. A diagnostic is suppressed only
    when every alternative is surely outside the mount.
    """
    if isinstance(pattern, RoutePattern):
        route = str(getattr(pattern, "_route", None) or pattern)
        return (_CONVERTER.split(route)[0],)
    if isinstance(pattern, RegexPattern):
        endpoint_fullmatch = bool(getattr(pattern, "_is_endpoint", False)) and pattern.regex.pattern.endswith("$")
        starts: list[str] = []
        for alternative in _top_level_alternatives(pattern.regex.pattern):
            if alternative.startswith("^"):
                starts.append(_literal_prefix(alternative.removeprefix("^")))
            elif endpoint_fullmatch:
                starts.append(_literal_prefix(alternative))
            else:
                starts.append("")
        return tuple(starts)
    return ("",)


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


def _octal_escape(fragment: str, index: int) -> tuple[str | None, int]:
    """Read an octal escape such as ``\\057`` at ``index``. None when malformed."""
    digits = ""
    cursor = index + 1
    while cursor < len(fragment) and len(digits) < 3 and fragment[cursor] in "01234567":
        digits += fragment[cursor]
        cursor += 1
    if not digits:
        return None, index + 2
    value = int(digits, 8)
    return (chr(value) if value else None), cursor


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


def _class_atom(body: str, index: int) -> tuple[str | None, int]:
    """Read one character of a character class. None for a class such as \\d."""
    char = body[index]
    if char != "\\":
        return char, index + 1
    escaped = body[index + 1] if index + 1 < len(body) else ""
    if escaped in ("x", "u", "U"):
        return _hex_escape(body, index)
    if escaped == "0":
        return _octal_escape(body, index)
    if escaped.isdigit():
        # A backreference or an octal escape: the caller cannot be sure.
        return None, index + 2
    if escaped == "N":
        return _named_escape(body, index)
    if escaped in _CONTROL_ESCAPES:
        # The character that the escape stands for, not its letter.
        return _CONTROL_ESCAPES[escaped], index + 2
    if escaped in ("d", "w", "s", "D", "W", "S"):
        # A set of characters, not one: the caller cannot be sure.
        return None, index + 2
    if escaped.isalnum():
        # An escape that we do not know: the caller cannot be sure.
        return None, index + 2
    return escaped, index + 2


def _class_can_match_slash(body: str, *, negated: bool) -> bool:
    """Whether a character class can match a slash. True when unsure."""
    matched = False
    index = 0
    while index < len(body):
        first, index = _class_atom(body, index)
        if first is None:
            return True
        if index < len(body) - 1 and body[index] == "-":
            last, index = _class_atom(body, index + 1)
            if last is None or ord(first) > ord(last):
                return True
            # Check the bounds: a Unicode range can be far too broad to list.
            if ord(first) <= ord("/") <= ord(last):
                matched = True
        elif first == "/":
            matched = True
    return not matched if negated else matched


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
            if escaped == "0":
                value, index = _octal_escape(fragment, index)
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
            if _can_match_slash(inner) or _NAMED_GROUP_START.search(inner) or _has_anchor(inner):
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


def _parameter_converters(pattern: Any) -> tuple[tuple[str, Any], ...]:
    """Return the Django converter of each parameter of a pattern, by name."""
    if not isinstance(pattern, RoutePattern):
        return ()
    route = str(getattr(pattern, "_route", None) or pattern)
    return tuple(
        (match.group("name"), pattern.converters[match.group("name")])
        for match in _CONVERTER.finditer(route)
        if match.group("name") in pattern.converters
    )


def _has_custom_converter(route: _Route) -> bool:
    """Whether resolving a URL of the route would run converter application code."""
    return any(type(converter) not in _BUILTIN_CONVERTERS for _name, converter in route.parameter_converters)


def _pattern_has_custom_converter(pattern: Any) -> bool:
    """Whether matching ``pattern`` would run an application converter."""
    if not isinstance(pattern, RoutePattern):
        return False
    return any(type(converter) not in _BUILTIN_CONVERTERS for converter in pattern.converters.values())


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


def _rest_covers(prefix: str, allows_empty: bool, path: str) -> bool:
    """Whether an earlier ``prefix`` + rest wildcard matches every ``path``."""
    if not path.startswith(prefix) or "\n" in path:
        # A dot does not match a newline.
        return False
    if allows_empty:
        return True
    # A placeholder can match the empty string. Only literal text after the
    # prefix proves that every URL represented by this template has a rest.
    suffix = _PARAMETER.sub("", path[len(prefix) :])
    return bool(suffix)


class _PrefixIndex:
    """Guaranteed literal prefixes of the earlier patterns, for the shadow check.

    A pattern is indexed by its first path segment, so a candidate checks one
    bucket per prefix of its own first segment instead of every pattern. An
    entry also remembers whether its pattern has an application converter:
    resolving a path through it would run that converter.
    """

    def __init__(self) -> None:
        self._by_first_segment: dict[str, list[tuple[str, bool]]] = {}
        self._unanchored = 0
        self._unanchored_converters = 0

    def add(self, prefix: str, *, custom_converter: bool = False) -> None:
        """Record literal text that every match of one earlier pattern starts with."""
        segment = (prefix[1:] if prefix.startswith("/") else prefix).split("/", 1)[0]
        if not segment:
            # An unanchored pattern, or "/" which every path starts with.
            self._unanchored += 1
            self._unanchored_converters += custom_converter
            return
        self._by_first_segment.setdefault(segment, []).append((prefix, custom_converter))

    def may_match(self, path: str) -> bool:
        """Whether an earlier pattern can match ``path``."""
        return self._may_match(path, custom_only=False)

    def may_match_custom_converter(self, path: str) -> bool:
        """Whether an earlier pattern with an application converter can match ``path``.

        Resolving ``path`` would run ``to_python()`` of that converter, so the
        caller keeps the route unverified instead.
        """
        return self._may_match(path, custom_only=True)

    def _may_match(self, path: str, *, custom_only: bool) -> bool:
        unanchored = self._unanchored_converters if custom_only else self._unanchored
        if unanchored:
            return True
        segment = (path[1:] if path.startswith("/") else path).split("/", 1)[0]
        for length in range(1, len(segment) + 1):
            for prefix, custom_converter in self._by_first_segment.get(segment[:length], ()):
                if custom_only and not custom_converter:
                    continue
                if path.startswith(prefix):
                    return True
        return False


def _owns_some_url(
    route: _Route,
    resolver: URLResolver,
    shadows: list[tuple[str, bool]],
    possible: _PrefixIndex,
    skipped: set[str],
) -> bool | None:
    """Whether Django can hand some URL of the route to its callback.

    True means it owns a URL, False that it does not, and None that a probe
    raised, so ownership is unproven and the operation stays unverified.

    Django serves the first pattern that matches. For a static path, that is
    the exact lookup. A parameterized path has no finite sample list, so only
    an earlier ``literal + rest`` pattern proves that all of its URLs are
    shadowed; a missed sample proves nothing.
    """
    if "{" in route.path:
        return not any(_rest_covers(prefix, allows_empty, route.path) for prefix, allows_empty in shadows)

    if _has_custom_converter(route):
        # Resolving the URL would run the converter's application code. Keep
        # the route, and the witness marks it as unverified.
        return True

    sample = route.path
    if not possible.may_match(sample):
        # No earlier pattern can match the only URL of a static path. Skip the
        # probe, and do not replay a URLconf regex that might backtrack. The
        # route's own chain must still reach it: a greedy converter can eat
        # the literal that follows it.
        return _chain_matches(route.chain, sample)
    if possible.may_match_custom_converter(sample):
        # An earlier pattern would run an application converter while the
        # resolver tries it. Keep the route unverified instead of running it.
        return True
    # The full resolver is authoritative for a concrete path. A partial
    # resolver-chain check can be inconclusive, so it never publishes a route.
    try:
        match = resolver.resolve(sample)
    except Resolver404:
        # The only URL of a static path is not served: do not publish it.
        return False
    except Exception as exc:
        # A registered converter can raise on the path. That is not proof
        # about the route, so keep it unverified and report it.
        logger.warning("Could not resolve the sample URL %r of Django URL pattern %r: %s", sample, route.path, exc)
        skipped.add(f"could not resolve a sample URL {sample!r} of the Django URL pattern {route.path!r}: {exc}")
        return None
    # The sample is exact for a static path, so an earlier owner proves it.
    return match.func is route.callback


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


def _sample_candidates(pattern: str) -> list[str]:
    """Return sample values that the parameter regex matches."""
    if _repeats_ambiguously(pattern):
        # No sample is worth a possible catastrophic backtrack.
        return []
    try:
        compiled = re.compile(pattern)
    except re.error:
        # A fragment can be valid only inside its full expression, such as a
        # backreference to a group of another part. It has no sample alone,
        # and the operation is marked unverified instead of aborting the mount.
        return []
    return [sample for sample in _WITNESS_SAMPLES if compiled.fullmatch(sample)]


def _likely_combinations(candidates: list[list[str]]) -> Iterator[tuple[str, ...]]:
    """Try the first value of every parameter, then one changed parameter at a time.

    A truncated product varies the last parameters fastest, so it can try only
    combinations where an early parameter keeps its first value.
    """
    first = tuple(options[0] for options in candidates)
    yield first
    for index, options in enumerate(candidates):
        for value in options[1:]:
            combination = list(first)
            combination[index] = value
            yield tuple(combination)


def _witness(route: _Route, resolver: URLResolver, possible: _PrefixIndex) -> bool | None:
    """Whether a concrete URL of the route resolves to its callback.

    True means that one was found. None means that no witness can be built or
    that the search did not prove one: a custom converter (application code),
    a parameter without a sample, an empty parameter value, or a truncated
    search. A missing witness never drops a template - the ownership check
    skips one only with a proof.
    """
    if _has_custom_converter(route):
        return None

    names = [match.group(0)[1:-1] for match in _PARAMETER.finditer(route.path)]
    if not names:
        # A static path is its own witness: the chain is literal and the
        # ownership check already resolved it when an earlier pattern existed.
        # An earlier application converter keeps it unverified instead.
        return None if possible.may_match_custom_converter(route.path) else True

    patterns = dict(route.parameter_patterns)
    candidates: list[list[str]] = []
    for name in names:
        pattern = patterns.get(name)
        options = _sample_candidates(pattern) if pattern is not None else []
        if not options:
            return None
        candidates.append(options)

    total = 1
    for options in candidates:
        total *= len(options)
    combinations: Iterator[tuple[str, ...]] = itertools.product(*candidates)
    if total > _MAX_WITNESS_ATTEMPTS:
        combinations = _likely_combinations(candidates)
    for combination in itertools.islice(combinations, _MAX_WITNESS_ATTEMPTS):
        concrete = route.path
        for name, value in zip(names, combination, strict=True):
            concrete = concrete.replace("{" + name + "}", value, 1)
        if not _chain_matches(route.chain, concrete):
            # The route's own chain does not reach this URL: not a witness.
            continue
        if not possible.may_match(concrete):
            # No earlier pattern can match, so resolution is guaranteed to
            # reach this callback. Skip the resolver, and its regexes.
            return None if any(value == "" for value in combination) else True
        if possible.may_match_custom_converter(concrete):
            # Resolving it would run the converter of an earlier pattern.
            continue
        try:
            match = resolver.resolve(concrete)
        except Resolver404:
            continue
        except Exception:
            # A converter or pattern raised on this value: try another one.
            continue
        if match.func is route.callback:
            if any(value == "" for value in combination):
                # A path parameter that only matches empty is not a URL that
                # a client can fill: keep the template, unverified.
                return None
            return True
    return None


def _rest_prefix(pattern: Any) -> tuple[str, bool] | None:
    """Return the literal prefix before a final ``.+``/``.*``, if there is one.

    This is the part of a pattern that is proven to cover every later URL with
    that prefix. A converter or group with a narrower expression is not proof.
    """
    if isinstance(pattern, RoutePattern):
        route = str(getattr(pattern, "_route", None) or pattern)
        for match in _CONVERTER.finditer(route):
            converter = pattern.converters.get(match.group("name"))
            if converter is None:
                continue
            if type(converter) is not PathConverter or converter.regex != ".+":
                if _can_match_slash(getattr(converter, "regex", "") or ""):
                    # Only the unmodified built-in path converter is a proven
                    # wildcard: a subclass can narrow its regex.
                    return None
                continue
            if match.end() != len(route) or _CONVERTER.search(route[: match.start()]):
                return None
            return route[: match.start()], False
        return None

    if isinstance(pattern, RegexPattern):
        expression = pattern.regex.pattern
        expression = expression.removeprefix("^").removesuffix("$").removesuffix(r"\Z")
        literal: list[str] = []
        index = 0
        while index < len(expression):
            char = expression[index]
            if char == "\\":
                if index + 1 >= len(expression) or expression[index + 1].isalnum():
                    return None
                literal.append(expression[index + 1])
                index += 2
                continue
            if char.isalnum() or char in _LITERAL_REGEX_CHARS:
                literal.append(char)
                index += 1
                continue
            group = _NAMED_GROUP_START.match(expression, index)
            if group is not None:
                end = _named_group_end(expression, index)
                if end is None:
                    return None
                inner = expression[group.end() : end - 1]
                if end == len(expression) and inner in (".+", ".*"):
                    return "".join(literal), inner == ".*"
                return None
            if char == "." and index + 1 < len(expression) and expression[index + 1] in "*+":
                if index + 2 != len(expression):
                    return None
                return "".join(literal), expression[index + 1] == "*"
            return None
    return None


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
    prefix: str | None = None,
    mount: str | None = None,
    excluded: tuple[str, ...] = (),
    shadowing: list[tuple[int, str, bool]] | None = None,
    possible: _PrefixIndex | None = None,
    skipped: set[str] | None = None,
) -> Iterator[_Route]:
    """Yield callbacks with their full resolver-relative paths, in URLconf order.

    ``prefix`` keeps only the paths under it: the URLconf already includes it.
    ``mount`` is the prefix that the URLconf omits, so it is added to each public
    path for the exclusion rules and the diagnostics. It skips the paths under
    ``excluded`` before converting them, so their diagnostics are not reported.

    ``shadowing`` collects ``(order, literal prefix, allows empty)`` for each
    earlier leaf pattern that ends in a plain ``.+``/``.*``, for the ownership
    check. The order is the depth-first order that Django tries.

    ``possible`` collects literal text that every match of each earlier pattern
    starts with, for the non-capturing ownership check. A pattern that is not
    an ancestor of the current route is the only one that can shadow it.

    ``skipped`` collects patterns with no OpenAPI form. When it is None, they
    go to ``diagnostics``.
    """
    root = getattr(resolver.pattern, "regex", None)
    chain = (root,) if root is not None else ()
    if shadowing is None:
        shadowing = []
    if possible is None:
        possible = _PrefixIndex()
    unsupported = diagnostics if skipped is None else skipped
    orders = itertools.count()
    yield from _walk_routes(
        resolver,
        "/",
        None,
        (),
        (),
        (),
        diagnostics,
        unsupported,
        prefix,
        mount,
        excluded,
        chain,
        orders,
        shadowing,
        possible,
        (),
    )


def _guaranteed_prefixes(base: str, pattern: Any) -> tuple[str, ...]:
    """Return literal text that every URL of ``pattern`` under ``base`` starts with."""
    literal = base.partition("{")[0]
    if literal != base:
        # A placeholder before the pattern can consume anything, so text after
        # it is not at a fixed place.
        return (literal,)
    return tuple(base + start for start in _literal_starts(pattern))


def _walk_routes(
    resolver: URLResolver,
    base: str,
    namespace: str | None,
    inherited_parameters: tuple[Parameter, ...],
    inherited_patterns: tuple[tuple[str, str], ...],
    inherited_converters: tuple[tuple[str, Any], ...],
    diagnostics: set[str],
    unsupported: set[str],
    prefix: str | None,
    mount: str | None,
    excluded: tuple[str, ...],
    chain: tuple[Any, ...],
    orders: Iterator[int],
    shadowing: list[tuple[int, str, bool]],
    possible: _PrefixIndex,
    ancestors: tuple[int, ...],
) -> Iterator[_Route]:
    """Walk one resolver in order. ``base`` is the path that Django consumed."""
    for entry in resolver.url_patterns:
        order = next(orders)
        if order >= _MAX_WALKED_PATTERNS:
            raise _WalkLimit(_MAX_WALKED_PATTERNS)
        skipped_resolver = False
        try:
            is_resolver = isinstance(entry, URLResolver)
            if is_resolver and id(entry) in ancestors:
                diagnostics.add(f"could not document the Django URL pattern {str(entry.pattern)!r}: it includes itself")
                continue
            if is_resolver and _is_bolt_urlconf(entry):
                # Reverse-only entries of Bolt's own routes: they exist for
                # reverse(), and their view always raises Http404.
                unsupported.add(
                    f"skipped the Django URL pattern {str(entry.pattern)!r}: "
                    "it includes Bolt's own URLconf, which serves no Django view"
                )
                continue
            entry_regex = getattr(entry.pattern, "regex", None)
            if isinstance(entry, URLPattern):
                # Recorded whatever the mount or exclusion: Django resolves it too.
                rest = _rest_prefix(entry.pattern)
                if rest is not None and "{" not in base + rest[0]:
                    shadowing.append((order, base + rest[0], rest[1]))
            public_base = base if mount is None else _join_path(mount, base)
            if excluded and _is_under_any(public_base, excluded, complete=False):
                continue
            converted = _pattern_to_openapi(entry.pattern, resolver=is_resolver)
            if converted is None:
                # A skipped resolver can hold application converters that a
                # later resolve would run, so its branch counts as unknown.
                skipped_resolver = is_resolver
                # Concatenate as Django does: a route does not add a slash.
                candidates = [base + start for start in _literal_starts(entry.pattern)]
                public_candidates = [c if mount is None else _join_path(mount, c) for c in candidates]
                if any(
                    (prefix is None or _may_be_under(candidate, prefix))
                    and not (excluded and _is_under_any(public, excluded, complete=False))
                    for candidate, public in zip(candidates, public_candidates, strict=True)
                ):
                    unsupported.add(
                        f"could not document the Django URL pattern {str(entry.pattern)!r}: it has no OpenAPI path form"
                    )
                continue
            for route, parameters in converted:
                path = base + route
                if prefix is not None and not _may_be_under(path, prefix):
                    continue
                public = path if mount is None else _join_path(mount, path)
                if excluded and _is_under_any(public, excluded, complete=not is_resolver):
                    continue
                all_parameters = _dedupe_parameters([*inherited_parameters, *parameters])
                if all_parameters is None:
                    unsupported.add(
                        f"could not document the Django URL pattern {str(entry.pattern)!r}: "
                        "the path repeats a parameter name"
                    )
                    if is_resolver:
                        # The children of this branch were not walked: their
                        # converters are unknown to a later resolve.
                        skipped_resolver = True
                    continue
                all_patterns = (*inherited_patterns, *_parameter_patterns(entry.pattern))
                all_converters = (*inherited_converters, *_parameter_converters(entry.pattern))

                if is_resolver:
                    yield from _walk_routes(
                        entry,
                        path,
                        _namespace(entry, namespace),
                        all_parameters,
                        all_patterns,
                        all_converters,
                        diagnostics,
                        unsupported,
                        prefix,
                        mount,
                        excluded,
                        (*chain, entry_regex) if entry_regex is not None else chain,
                        orders,
                        shadowing,
                        possible,
                        (*ancestors, id(entry)),
                    )
                    continue

                if isinstance(entry, URLPattern):
                    yield _Route(
                        path=path,
                        callback=entry.callback,
                        url_name=entry.name,
                        namespace=namespace,
                        parameters=all_parameters,
                        parameter_patterns=all_patterns,
                        parameter_converters=all_converters,
                        chain=(*chain, entry_regex) if entry_regex is not None else chain,
                        order=order,
                    )
        finally:
            for start in _guaranteed_prefixes(base, entry.pattern):
                possible.add(
                    start,
                    custom_converter=skipped_resolver or _pattern_has_custom_converter(entry.pattern),
                )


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
    """Detect methods without calling the Django view."""
    restrictions: list[set[str]] = []
    allowed = getattr(callback, "allowed_methods", None)
    if isinstance(allowed, (list, tuple, set, frozenset)) and allowed:
        restrictions.append({str(method).upper() for method in allowed})
    closure_methods = _closure_methods(callback)
    if closure_methods is not None:
        restrictions.append(set(closure_methods))

    view_class = getattr(callback, "view_class", None)
    class_methods = None
    if view_class is not None:
        class_methods = _class_methods(view_class, getattr(callback, "view_initkwargs", None))

    if restrictions:
        methods = restrictions[0]
        for restriction in restrictions[1:]:
            methods &= restriction
        if class_methods is not None:
            methods &= set(class_methods)
            return tuple(method for method in class_methods if method in methods)
        return tuple(method.upper() for method in _METHOD_ORDER if method.upper() in methods)
    if class_methods is not None:
        return class_methods

    # Django calls a function view for every method. Its code decides which
    # ones it answers, so no method list is definitive without a decorator.
    return tuple(method.upper() for method in _METHOD_ORDER)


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


def _operation(route: _Route, method: str, config: OpenAPIConfig, *, witness: bool | None = True) -> Operation:
    """Build a conservative OpenAPI operation for a Django callback.

    ``witness`` is None when discovery could not prove a URL of the route: the
    operation says so with an extension.
    """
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
            **({"django-openapi-unverified": True} if witness is None else {}),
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
    shadowing: list[tuple[int, str, bool]] = []
    possible = _PrefixIndex()
    result: list[DjangoOperation] = []
    seen_paths: set[str] = set()
    shadows: list[tuple[str, bool]] = []
    shadow_index = 0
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
        routes = _iter_routes(
            resolver,
            diagnostics,
            mount if clear else None,
            None if clear else prefix,
            excluded,
            shadowing,
            possible,
            unsupported,
        )
        for route in routes:
            # The earlier patterns that Django tries before this one.
            while shadow_index < len(shadowing) and shadowing[shadow_index][0] < route.order:
                _order, shadow_prefix, allows_empty = shadowing[shadow_index]
                shadows.append((shadow_prefix, allows_empty))
                shadow_index += 1

            if clear and not _path_under_prefix(route.path, mount):
                # A mount segment can fill a leading placeholder: /plugins fixes
                # <slug:tenant> in <slug:tenant>/status/.
                fixed = _fix_mount_prefix(route, mount, unsupported)
                if fixed is None:
                    continue
                route = fixed
            public_path = route.path if clear else _join_path(prefix, route.path)
            if clear:
                # Django matched the decoded path, so the mount prefix in it is
                # decoded. A client sends the prefix as configured, and the
                # suffix as the decoded text encoded once.
                base = "" if mount == "/" else mount
                suffix = public_path[len(base) :] if public_path.startswith(base) else public_path
                wire_path = prefix.rstrip("/") + _wire_path(suffix)
            else:
                wire_path = _join_path(prefix, _wire_path(route.path))

            if clear and mount != "/" and public_path == mount:
                # The mount wrapper gives Django "/" for the exact prefix, so
                # Django resolves the mount with a trailing slash: this pattern
                # cannot serve it. The slash form is not probed, because a later
                # pattern of the URLconf could run its application converter.
                unsupported.add(
                    f"could not document the Django URL pattern {route.path!r}: "
                    "the mount prefix is served with a trailing slash"
                )
                continue

            # The fixed template can land on an excluded path: check the final
            # one. The document key is the wire path, so either spelling of it
            # can be excluded.
            if excluded and (_is_under_any(public_path, excluded) or _is_under_any(wire_path, excluded)):
                continue

            # Django serves the first pattern that matches a path, for every
            # method. A later pattern on the same path never runs.
            if public_path in seen_paths:
                diagnostics.add(f"duplicate mounted Django operation: {public_path}")
                continue

            # A param template can overlap a catch-all that Django tries first:
            # only publish the route if it owns a URL that it can serve.
            owned = _owns_some_url(route, resolver, shadows, possible, unsupported)
            if owned is False:
                diagnostics.add(f"unreachable mounted Django operation: {public_path}")
                continue
            # A template has no finite sample list: find a witness when one is
            # cheap, and mark the operation unverified otherwise.
            witness = None if owned is None else _witness(route, resolver, possible)
            # Reserve the path only for an owner: a rejected candidate must not
            # stop a later literal pattern from serving the URL.
            seen_paths.add(public_path)

            for method in _view_methods(route.callback):
                result.append(
                    DjangoOperation(
                        method=method,
                        path=public_path,
                        wire_path=wire_path,
                        operation=_operation(route, method, config, witness=witness),
                    )
                )
    except _WalkLimit as exc:
        # A size cap is not a contradiction: strict mode does not raise for it.
        unsupported.add(
            f"stopped documenting the Django URL patterns mounted at {prefix}: "
            f"the URLconf expands past {exc.args[0]} patterns"
        )
        logger.warning("Stopped documenting Django URL patterns mounted at %s: the URLconf expands", prefix)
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
