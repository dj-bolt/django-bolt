"""Optional CPython class dictionary notifications for the native ORM.

These are public C APIs from Python 3.12, outside the stable ABI. Look
them up only when the native ORM is enabled. The normal identity checks
also support interpreters without these functions or a spare watcher.
"""

from __future__ import annotations

import ctypes
import sys
from contextlib import suppress
from types import ModuleType

from . import _core


def _django_classes():
    # Use only classes already loaded during setup. Don't import optional
    # backends or keep application models alive for the interpreter's lifetime.
    for name, module in sys.modules.copy().items():
        if type(name) is not str or not name.startswith(("django.db.", "django.utils.tree", "psycopg.types.")):
            continue
        if type(module) is ModuleType:
            for cls in tuple(vars(module).values()):
                if type(cls) is type and type(owner := vars(cls).get("__module__")) is str and owner == name:
                    yield cls


def _register(callback):
    # [] gives each use its own function object. Changing a shared
    # pythonapi function's signature can interfere with other extensions.
    get_dict = ctypes.pythonapi["PyType_GetDict"]
    get_dict.argtypes = (ctypes.py_object,)
    get_dict.restype = ctypes.py_object
    watch = ctypes.pythonapi["PyDict_Watch"]
    watch.argtypes = (ctypes.c_int, ctypes.py_object)
    watch.restype = ctypes.c_int
    add = ctypes.pythonapi["PyDict_AddWatcher"]
    add.argtypes = (ctypes.c_void_p,)
    add.restype = ctypes.c_int
    classes = tuple(_django_classes())
    # One slot lasts for the lifetime of the interpreter. Unwatching on
    # eviction would also remove notifications for other guards of the type.
    watcher = add(callback)
    if watcher < 0:
        return None

    # Subscribe at configuration time only. An error in another watcher
    # can call into the ORM mid-write, after CPython has selected the
    # subscribers. Subscribing lazily would miss that pending edit.
    observed = {}
    for cls in classes:
        # PyType_GetDict returns a new reference. Only read this dictionary.
        with suppress(OSError, RuntimeError, ValueError):
            data = get_dict(cls)
            if watch(watcher, data) == 0:
                observed[cls] = data
    return observed.get


def enable():
    if (
        sys.implementation.name == "cpython"
        and (3, 12) <= sys.version_info[:2] <= (3, 14)
        and hasattr(_core, "_orm_watch_classes")
    ):
        # Symbols can be absent or blocked and there are only a few
        # watcher slots per interpreter. Use live checks in that case.
        with suppress(AttributeError, ImportError, OSError, RuntimeError):
            _core._orm_watch_classes(_register)
