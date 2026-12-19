"""Guard the stdlib address objects that PostgreSQL uses for inet parameters."""

from __future__ import annotations

import ipaddress
import sys
from functools import lru_cache
from types import FunctionType, MemberDescriptorType, ModuleType

from . import _core
from ._orm_hooks import check_cached, constants

ADDRESSES = (ipaddress.IPv4Address, ipaddress.IPv6Address)
_DUMPER_HOOKS = frozenset(("__new__", "__init__", "__getattribute__", "__getattr__", "get_key", "quote", "upgrade"))
# Django constructs addresses from strings. Psycopg uses str(address) for
# client-side binding and packed, version and max_prefixlen for binary inet.
_HOOKS = frozenset(
    (
        "__new__",
        "__init__",
        "__setattr__",
        "__del__",
        "__str__",
        "__repr__",
        "__format__",
        "__int__",
        "__hash__",
        "__eq__",
        "__contains__",
        "__len__",
        "_ip",
        "_scope_id",
        "_version",
        "_max_prefixlen",
        "_ALL_ONES",
        "_HEXTET_COUNT",
        "_HEX_DIGITS",
        "_check_int_address",
        "_check_packed_address",
        "_ip_int_from_string",
        "_parse_octet",
        "_parse_hextet",
        "_split_scope_id",
        "_string_from_ip_int",
        "_compress_hextets",
        "_ipv4_mapped_ipv6_to_str",
        "ipv4_mapped",
        "packed",
        "version",
        "max_prefixlen",
    )
)


def _original(module, name, function):
    return (
        type(function) is FunctionType
        and function.__globals__ is vars(module)
        and function.__code__.co_qualname == name
    )


@lru_cache(maxsize=1)
def _guard(literal_hooks):
    exports = {}
    for name in ("ip_address", "v4_int_to_packed", "v6_int_to_packed"):
        function = vars(ipaddress).get(name)
        if not _original(ipaddress, name, function):
            return None
        exports[name] = function
    checks = []
    for cls in {base for address in ADDRESSES for base in address.__mro__[:-1]}:
        attrs = vars(cls)
        if type(cls) is not type or vars(ipaddress).get(cls.__name__) is not cls:
            return None
        exports[cls.__name__] = cls
        present = {}
        for name in _HOOKS.intersection(attrs):
            item = attrs[name]
            if name in ("_ip", "_scope_id"):
                if type(item) is not MemberDescriptorType or item.__objclass__ is not cls or item.__name__ != name:
                    return None
            elif name == "_HEX_DIGITS":
                if type(item) is not frozenset or any(type(digit) is not str for digit in item):
                    return None
            elif name in ("_version", "_max_prefixlen", "_ALL_ONES", "_HEXTET_COUNT"):
                if type(item) is not int:
                    return None
            elif name not in ("version", "max_prefixlen") or type(item) is not int:
                method = item.fget if type(item) is property else item
                if type(item) in (staticmethod, classmethod):
                    method = item.__func__
                if not _original(ipaddress, f"{cls.__name__}.{name}", method):
                    return None
            present[name] = item
        checks.append(constants(attrs, literal_hooks | (_HOOKS - present.keys()), **present))
    checks.append(constants(vars(ipaddress), **exports))
    return _core._OrmGuard(tuple(checks))


def ordinary(literal_hooks):
    operations = sys.modules.get("django.db.backends.postgresql.operations")
    return check_cached(_guard, literal_hooks) and (
        operations is None or type(operations) is ModuleType and vars(operations).get("Inet") is ipaddress.ip_address
    )


def _driver(database, cls):
    # Registration by qualified name is lazy. Inspect the current map
    # without asking a connection to resolve or construct a custom dumper.
    if (
        type(database) is not ModuleType
        or database is not sys.modules.get("psycopg")
        or type(net := sys.modules.get("psycopg.types.net")) is not ModuleType
        or type(adapt := sys.modules.get("psycopg.adapt")) is not ModuleType
        or type(registry := vars(database).get("adapters")) is not vars(adapt).get("AdaptersMap")
        or type(maps := vars(registry).get("_dumpers")) is not dict
    ):
        return False
    for mode, name in (("s", "AddressBinaryDumper"), ("b", "AddressBinaryDumper"), ("t", "InterfaceDumper")):
        mapping = maps.get(mode)
        dumper = vars(net).get(name)
        if (
            type(mapping) is not dict
            or mapping.get(cls, mapping.get("ipaddress." + cls.__name__)) is not dumper
            or not issubclass(type(dumper), type)
            or not _DUMPER_HOOKS.isdisjoint(attrs := type.__getattribute__(dumper, "__dict__"))
            or not _original(net, f"{name}.dump", attrs.get("dump"))
        ):
            return False
    return True


def literal(value, database, literal_hooks):
    if not ordinary(literal_hooks):
        return False
    try:
        if type(value._ip) is not int:
            return False
        if type(value) is ADDRESSES[1] and value._scope_id is not None and type(value._scope_id) is not str:
            return False
    except AttributeError:
        return False
    return database is None or _driver(database, type(value))
