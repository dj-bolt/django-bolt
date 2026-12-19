"""Check Django hooks without binding application descriptors."""

from __future__ import annotations

from functools import _lru_cache_wrapper, partial
from types import FunctionType, MappingProxyType, MethodType

from django import VERSION
from django.db.models import ManyToManyField, Q, query
from django.db.models.query_utils import class_or_instance_method
from django.utils import tree
from django.utils.functional import cached_property

from . import _core

# copyreg can populate __slotnames__ after a guard has run. From Python
# 3.14, reading __annotations__ can also add two private cache attributes.
# These keys do not alter field, descriptor or query behavior.
CLASS_METADATA = frozenset(
    (
        "__module__",
        "__doc__",
        "__qualname__",
        "__firstlineno__",
        "__static_attributes__",
        "__slotnames__",
        "__annotations__",
        "__annotate_func__",
        "__annotations_cache__",
    )
)


def _native(method):
    if type(method) is FunctionType and type(method.__module__) is str and method.__module__.startswith("django.db."):
        return method
    return None


def stock(name, value):
    """An application can install a hook before Bolt loads."""
    if name == "get_class_lookups" and type(value) is classmethod:
        cached = value.__func__
        value = vars(cached).get("__wrapped__") if type(cached) is _lru_cache_wrapper else None
    elif (name in ("_contains_aggregate", "_contains_over_clause") and type(value) is classmethod) or (
        name == "merge_dicts" and type(value) is staticmethod
    ):
        value = value.__func__
    elif name == "get_lookups" and type(value) is class_or_instance_method:
        value = value.instance_method
    elif (
        name
        in (
            "cached_col",
            "cache_name",
            "accessor_name",
            "unique",
            "path_infos",
            "reverse_path_infos",
            "name",
            "single_alias",
            "contains_aggregate",
            "contains_over_clause",
            "output_field",
            "identity",
        )
        and type(value) is cached_property
    ):
        value = value.func
    elif name in ("target_field", "is_simple_lookup") and type(value) is property:
        value = value.fget
    return _native(value) is not None and value.__globals__.get("__name__") is value.__module__


def django_hooks(classes, names):
    """Keep live class dictionaries. Attribute access could bind a descriptor."""
    checks = {}
    for base in {base for cls in classes for base in cls.__mro__[:-1]}:
        attrs = vars(base)
        present = tuple((name, attrs[name]) for name in names if name in attrs and stock(name, attrs[name]))
        absent = frozenset(names).difference(name for name, _ in present)
        checks[base] = (base if type(base) is type else attrs, absent, present)
    return checks


def check_cached(factory, /, *classes):
    """Keep a temporary backend override from disabling a renderer permanently.

    Each factory holds a single guard. An override already installed on the
    first call can produce None or a guard that expects a method to be absent.
    Rebuild after a failed check and revalidate every hit.
    """
    guard = factory(*classes)
    if guard is not None and guard.unchanged():
        return True
    factory.cache_clear()
    return False


def class_hooks(cls, names, **defaults):
    """Check methods and inherited constants. Stop checking a constant at its first definition."""
    checks = django_hooks((cls,), names)
    for base in cls.__mro__[:-1]:
        if not defaults:
            break
        source, absent, present = checks[base]
        attrs = vars(base) if source is base else source
        for name in tuple(defaults):
            if (value := attrs.get(name, _UNSUPPORTED)) is _UNSUPPORTED:
                continue
            expected = defaults.pop(name)
            if type(value) is not type(expected) or value != expected:
                return None
            present += ((name, value),)
        checks[base] = source, absent.union(defaults), present
    return None if defaults else tuple(checks.values())


_UNSUPPORTED = object()


def original(owner, name, kind=FunctionType):
    """Keep only Django's own methods. A wrapper can copy the original function's metadata."""
    value = vars(owner).get(name)
    if type(value) is not kind:
        return _UNSUPPORTED
    if kind is cached_property:
        method = value.func
    else:
        method = value.__func__ if kind is classmethod else value.fget if kind is property else value
    # WhereNode inherits its constructor and cloning helper from django.utils.
    node = owner is tree.Node and type(method) is FunctionType and method.__globals__ is vars(tree)
    if (node or stock(name, method)) and method.__qualname__ == f"{owner.__qualname__}.{name}":
        return value
    return _UNSUPPORTED


def configure_method(owner, name, previous, replacement, *, enabled):
    """Only replace Django's method, even if another app ran before Bolt loaded."""
    current = vars(owner).get(name)
    if enabled:
        if current is previous and current is original(owner, name):
            setattr(owner, name, replacement)
    elif current is replacement:
        setattr(owner, name, previous)


def constants(mapping, missing=(), **values):
    """Check type namespaces and live mappings without binding descriptors."""
    if type(mapping) is not type and type(mapping) is not MappingProxyType and type(mapping) is not dict:
        # Preserve custom metaclasses' choice of __dict__. Never observe
        # a different class dictionary from the one used by the guard.
        mapping = vars(mapping)
    if type(mapping) is dict:
        mapping = MappingProxyType(mapping)
    return mapping, frozenset(missing), tuple(values.items())


def through_accessors(field, remote):
    """Verify the two partials Django installs to select a many-to-many link's keys."""
    forward = vars(field).get("m2m_field_name")
    reverse = vars(field).get("m2m_reverse_field_name")
    for accessor, method in (
        (forward, ManyToManyField._get_m2m_attr),
        (reverse, ManyToManyField._get_m2m_reverse_attr),
    ):
        if (
            type(accessor) is not partial
            or type(accessor.func) is not MethodType
            or accessor.func.__self__ is not field
            or accessor.func.__func__ is not method
            or len(accessor.args) != 2
            or accessor.args[0] is not remote
            or type(accessor.args[1]) is not str
            or accessor.args[1] != "name"
            or accessor.keywords
        ):
            return None
    return forward, reverse


# A field subclass can customize its value conversion without changing how
# Django finds other fields. Never use that column, even as a predicate.
_FIELD_METADATA = frozenset(
    ("__getattribute__", "__getattr__", "__dict__", "__bool__", "name", "attname", "is_relation", "remote_field")
)


def custom_scalar(field, cls, standard):
    for base in cls.__mro__:
        if base in standard:
            data = object.__getattribute__(field, "__dict__")
            return (
                type(data) is dict
                and data.get("is_relation") is False
                and data.get("remote_field") is None
                and data.get("concrete") is True
                and type(data.get("name")) is str
                and type(data.get("attname")) is str
            )
        if not _FIELD_METADATA.isdisjoint(vars(base)):
            return False
    return False


# QuerySet builds Q objects even for simple keyword filters. A replacement
# can change the predicate before Django resolves its first lookup.
Q_HOOKS = (
    constants(vars(query), Q=Q),
    constants(Q, ("__new__",), __init__=original(Q, "__init__"), __invert__=original(Q, "__invert__")),
)


def _connectors():
    values = vars(Q).get("connectors")
    if (
        type(values) is tuple
        and len(values) == 4
        and values[0] is None
        and all(type(value) is str for value in values[1:])
        and values == (None, "AND", "OR", "XOR")
    ):
        return values
    return object()


# Q.__invert__ delegates to copy() and negate(). Django 6.1 also
# validates connector names in both __init__ and create().
_Q_CLASSMETHODS = ("create", "_check_connector")
Q_CONSTRUCTION_HOOKS = (
    constants(
        Q,
        ("copy", "negate", "children", "connector", "negated", "__getattribute__", "__getattr__", "__setattr__"),
        default="AND",
        connectors=_connectors(),
    ),
    constants(Q, **{name: original(Q, name, classmethod) for name in _Q_CLASSMETHODS})
    if VERSION >= (6, 1)
    else constants(Q, _Q_CLASSMETHODS),
    constants(tree.Node, copy=original(tree.Node, "__copy__")),
)
standard_q = _core._OrmGuard((*Q_HOOKS, *Q_CONSTRUCTION_HOOKS)).unchanged
