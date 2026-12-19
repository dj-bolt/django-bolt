"""Recognize the standard JSON codecs without running serialization hooks."""

from __future__ import annotations

import datetime
import decimal
import json
import sys
import uuid
from functools import _lru_cache_wrapper, lru_cache, partial
from types import FunctionType, MemberDescriptorType, ModuleType

from django.db.models import JSONField
from django.utils import duration, timezone
from django.utils.functional import Promise

from . import _core
from ._orm_hooks import check_cached, constants

_ENCODER_MODULE = json.encoder
_DECODER_MODULE = json.decoder
_SCANNER = json.scanner
_BASE = _ENCODER_MODULE.JSONEncoder
_DEFAULT = vars(json).get("_default_encoder")
_DECODER = _DECODER_MODULE.JSONDecoder
_UUID = uuid.UUID
_LOADS = json.loads
# Instantiating the encoder and assigning its options can also run descriptors.
_ACCESS = (
    "__new__",
    "__getattribute__",
    "__getattr__",
    "__setattr__",
    "__del__",
)
_OPTIONS = (
    *_ACCESS,
    "skipkeys",
    "ensure_ascii",
    "check_circular",
    "allow_nan",
    "sort_keys",
    "indent",
)
_DECODER_OPTIONS = (
    *_ACCESS,
    "object_hook",
    "object_pairs_hook",
    "parse_float",
    "parse_int",
    "parse_constant",
    "strict",
    "parse_object",
    "parse_array",
    "parse_string",
    "memo",
    "scan_once",
)


def _original(module, name, function):
    # A replacement installed before Bolt loads can copy __qualname__.
    return (
        type(function) is FunctionType
        and function.__globals__ is vars(module)
        and function.__code__.co_qualname == name
    )


# The common Jsonb path compares the deferred serializer by identity.
# A callback installed before import must never become the trusted default.
_DUMPS = json.dumps if _original(json, "dumps", json.dumps) else None


def _accelerator(name, module=None):
    # A replacement may already be installed on json.encoder or json.decoder
    # at import time. Check against the underlying accelerator or Python fallback.
    extension = sys.modules.get("_json")
    if type(extension) is ModuleType:
        return vars(extension).get(name)
    if module is None:
        return None
    name = "py_" + name
    fallback = vars(module).get(name)
    return fallback if _original(module, name, fallback) else None


def _adapter_checks(adapter):
    # The wrapper's slots are also read during the final parameter walk.
    driver = sys.modules.get("psycopg.types.json")
    if (
        type(driver) is not ModuleType
        or vars(driver).get("Jsonb") is not adapter
        or type(wrapper := vars(driver).get("_JsonWrapper")) is not type
        or adapter.__base__ is not wrapper
        or not _original(driver, "_JsonWrapper.__init__", init := vars(wrapper).get("__init__"))
        or type(obj := vars(wrapper).get("obj")) is not MemberDescriptorType
        or type(dumps := vars(wrapper).get("dumps")) is not MemberDescriptorType
    ):
        return None
    hooks = ("__new__", "__setattr__", "__getattribute__", "__getattr__")
    return (
        constants(vars(adapter), (*hooks, "__init__", "dumps", "obj")),
        constants(vars(wrapper), hooks, __init__=init, dumps=dumps, obj=obj),
    )


@lru_cache(maxsize=1)
def _adapter(adapter):
    checks = _adapter_checks(adapter)
    return _core._OrmGuard(checks) if checks is not None else None


@lru_cache(maxsize=3)
def _guard(encoder):
    if _DUMPS is None or not _original(
        _ENCODER_MODULE, "_make_iterencode", make := vars(_ENCODER_MODULE).get("_make_iterencode")
    ):
        return None
    methods = {}
    for name in ("__init__", "encode", "iterencode", "default"):
        if not _original(_ENCODER_MODULE, f"JSONEncoder.{name}", method := vars(_BASE).get(name)):
            return None
        methods[name] = method
    for name in ("item_separator", "key_separator"):
        if type(value := vars(_BASE).get(name)) is not str:
            return None
        methods[name] = value
    checks = (
        constants(vars(_BASE), _OPTIONS, **methods),
        constants(
            vars(_ENCODER_MODULE),
            JSONEncoder=_BASE,
            _make_iterencode=make,
            c_make_encoder=_accelerator("make_encoder"),
            encode_basestring_ascii=_accelerator("encode_basestring_ascii", _ENCODER_MODULE),
        ),
        constants(vars(json), encoder=_ENCODER_MODULE, JSONEncoder=_BASE, dumps=_DUMPS),
    )
    if encoder is None:
        return _core._OrmGuard((*checks, constants(vars(json), _default_encoder=_DEFAULT)))
    # Don't import optional drivers or the serializer registry during startup.
    operations = sys.modules.get("django.db.backends.postgresql.operations")
    if (
        type(operations) is not ModuleType
        or type(adapter := vars(operations).get("Jsonb")) is not type
        or (adapter_checks := _adapter_checks(adapter)) is None
        or type(factory := vars(operations).get("get_json_dumps")) is not _lru_cache_wrapper
        or not _original(operations, "get_json_dumps", vars(factory).get("__wrapped__"))
    ):
        return None
    checks = (
        *checks,
        *adapter_checks,
        constants(vars(operations), get_json_dumps=factory, json=json, partial=partial, Jsonb=adapter),
    )
    if encoder is _BASE:
        return _core._OrmGuard(checks)
    serializers = sys.modules.get("django.core.serializers.json")
    if (
        type(serializers) is not ModuleType
        or vars(serializers).get("DjangoJSONEncoder") is not encoder
        or not _original(serializers, "DjangoJSONEncoder.default", default := vars(encoder).get("default"))
        or not _original(timezone, "is_aware", timezone.is_aware)
        or not _original(duration, "duration_iso_string", duration.duration_iso_string)
        or not _original(
            duration, "_get_duration_components", components := vars(duration).get("_get_duration_components")
        )
        or not _original(uuid, "UUID.__str__", stringify := vars(_UUID).get("__str__"))
    ):
        return None
    return _core._OrmGuard(
        (
            *checks,
            constants(vars(encoder), (*_OPTIONS, *(methods.keys() - {"default"})), default=default),
            constants(
                vars(serializers),
                DjangoJSONEncoder=encoder,
                duration_iso_string=duration.duration_iso_string,
                is_aware=timezone.is_aware,
                datetime=datetime,
                decimal=decimal,
                uuid=uuid,
                Promise=Promise,
            ),
            constants(vars(uuid), UUID=_UUID),
            constants(vars(_UUID), ("__getattribute__",), __str__=stringify),
            constants(vars(duration), _get_duration_components=components),
        )
    )


def ordinary_encoder(encoder):
    return (
        type(encoder) is type
        and (encoder is _BASE or (encoder.__base__ is _BASE and len(encoder.__mro__) == 3))
        and check_cached(_guard, encoder)
    )


@lru_cache(maxsize=1)
def _decoder_guard():
    if _DUMPS is None or not _original(json, "loads", _LOADS):
        return None
    methods = {}
    for name in ("__init__", "decode", "raw_decode"):
        if not _original(_DECODER_MODULE, f"JSONDecoder.{name}", method := vars(_DECODER).get(name)):
            return None
        methods[name] = method
    parser = {}
    for name in ("JSONObject", "JSONArray"):
        if not _original(_DECODER_MODULE, name, method := vars(_DECODER_MODULE).get(name)):
            return None
        parser[name] = method
    return _core._OrmGuard(
        (
            constants(vars(_DECODER), _DECODER_OPTIONS, **methods),
            constants(vars(json), decoder=_DECODER_MODULE, JSONDecoder=_DECODER, loads=_LOADS, dumps=_DUMPS),
            constants(
                vars(_DECODER_MODULE),
                JSONDecoder=_DECODER,
                scanstring=_accelerator("scanstring", _DECODER_MODULE),
                scanner=_SCANNER,
                **parser,
            ),
            constants(vars(_SCANNER), make_scanner=_accelerator("make_scanner", _SCANNER)),
        )
    )


def _ordinary_default():
    # json.dumps(obj) dispatches through a shared, mutable encoder instance.
    # Validate its current attributes after the class and module identities.
    if type(_DEFAULT) is not _BASE or not check_cached(_guard, None):
        return False
    data = vars(_DEFAULT)
    return (
        type(data) is dict
        and len(data) == 6
        and all(type(key) is str for key in data)
        and data.get("skipkeys") is False
        and data.get("ensure_ascii") is True
        and data.get("check_circular") is True
        and data.get("allow_nan") is True
        and data.get("sort_keys") is False
        and data.get("indent", False) is None
    )


def ordinary_decoder_field(field):
    """A worker may render SQL for an explicit standard decoder. It retains hydration."""
    if type(field) is not JSONField or type(data := vars(field)) is not dict:
        return False
    if data.get("decoder") is not _DECODER or not check_cached(_decoder_guard):
        return False
    encoder = data.get("encoder")
    return _ordinary_default() if encoder is None else ordinary_encoder(encoder)


def ordinary_parameter(value):
    if not check_cached(_adapter, type(value)):
        return False
    dumps = value.dumps
    if dumps is None or dumps is _DUMPS:
        return _ordinary_default()
    # get_json_dumps() caches a mutable partial. Check its live arguments
    # again at binding time, even if the field passed the earlier SQL walk.
    return (
        type(dumps) is partial
        and dumps.func is json.dumps
        and not dumps.args
        and type(options := dumps.keywords) is dict
        and len(options) == 1
        and type(key := next(iter(options))) is str
        and key == "cls"
        and ordinary_encoder(options[key])
    )
