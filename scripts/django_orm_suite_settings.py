"""PostgreSQL settings for Django's own runtests.py, launched by django_orm_suite.py."""

from __future__ import annotations

import json
import os
import sys

import test_sqlite

PASSWORD_HASHERS = test_sqlite.PASSWORD_HASHERS
SECRET_KEY = test_sqlite.SECRET_KEY
USE_TZ = test_sqlite.USE_TZ
if hasattr(test_sqlite, "DEFAULT_AUTO_FIELD"):
    DEFAULT_AUTO_FIELD = test_sqlite.DEFAULT_AUTO_FIELD

DATABASES = {
    alias: {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": f"{os.environ['BOLT_SUITE_PREFIX']}_{alias}",
        "USER": os.environ["PGUSER"],
        "HOST": os.environ["PGHOST"],
        "PORT": os.environ["PGPORT"],
        "OPTIONS": json.loads(os.environ["BOLT_SUITE_OPTIONS"]),
    }
    for alias in ("default", "other")
}

# runtests.py replaces INSTALLED_APPS with this list before django.setup().
_required = getattr(sys.modules["__main__"], "ALWAYS_INSTALLED_APPS", None)
if os.environ["BOLT_SUITE_MODE"] == "candidate":
    BOLT_ASYNC_ORM_WRITES_ON_LOOP = True
    INSTALLED_APPS = ["django_bolt.orm"]
    if _required is not None and "django_bolt.orm" not in _required:
        _required.append("django_bolt.orm")

# A runtests.py subprocess launched by a test must never write the outer report.
if _required is not None and os.environ.setdefault("BOLT_SUITE_PID", str(os.getpid())) == str(os.getpid()):
    TEST_RUNNER = "django_orm_suite.SuiteRunner"
