"""Settings of the example project, with the database and static root in a temporary directory.

The benchmark script and the CodSpeed fixture set BOLT_BENCH_DIR before Django starts.
Each run leaves the database of the example project intact.
"""

from __future__ import annotations

import os
from pathlib import Path

from testproject.settings import *  # noqa: F403

_BENCH_DIR = Path(os.environ["BOLT_BENCH_DIR"])

DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": _BENCH_DIR / "db.sqlite3"}}
STATIC_ROOT = _BENCH_DIR / "staticfiles"
