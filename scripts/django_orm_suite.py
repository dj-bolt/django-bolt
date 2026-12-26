"""Compare a pinned Django tests/runtests.py suite on PostgreSQL.

Set DJANGO_BOLT_TEST_POSTGRES_DSN to a test server with CREATEDB privileges.
Install Python 3.12+, a built Bolt wheel and Django from uv.lock or one of
scripts/django_orm_parity.py's PINNED_SDISTS.
For a complete run, see Django's tests/requirements/{py3,postgres}.txt.
Django also uses GNU gettext. Large schemas may need a higher PostgreSQL
max_locks_per_transaction setting (512 worked on PostgreSQL 17).
Omit labels for Django's full discovery or pass dotted test names.
The SQL monitor checks ORM dispatches within the parent run_suite() call,
reporting test methods and fixture work separately.

    python scripts/django_orm_suite.py --report results.json
    python scripts/django_orm_suite.py async.test_async_queryset basic.tests
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import subprocess
import sys
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory

import psycopg
from django.apps import apps
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

if __package__:
    from . import django_orm_parity as parity
else:
    import django_orm_parity as parity


class SuiteRunner(parity.ParityRunner):
    """Observe only the outer run. Django tests exercise nested runners too."""

    running = False

    def run_suite(self, suite, **kwargs):
        if SuiteRunner.running:
            return super().run_suite(suite, **kwargs)
        candidate = os.environ["BOLT_SUITE_MODE"] == "candidate"
        if apps.is_installed("django_bolt.orm") != candidate:
            raise RuntimeError("Unexpected django_bolt.orm registration")
        self.coverage = parity.StatementCoverage(include_fixtures=True) if candidate else None
        SuiteRunner.running = True
        try:
            with self.coverage.monitor() if self.coverage else nullcontext():
                return super().run_suite(suite, **kwargs)
        finally:
            SuiteRunner.running = False

    def suite_result(self, suite, result, **kwargs):
        failures = super().suite_result(suite, result, **kwargs)
        if failures or not hasattr(self, "coverage"):
            return failures
        if not result.testsRun or not result.wasSuccessful():
            raise RuntimeError("Django did not complete a successful test run")
        flags = ["suite"]
        if self.coverage:
            self.coverage.verify(owned=True, writes=True)
            flags.extend(("standalone", "writes", "require_native"))
        data = parity.report_data(self.outcomes, self.coverage, flags)
        Path(os.environ["BOLT_SUITE_RESULT"]).write_text(json.dumps(data))
        return failures


@contextmanager
def databases(params):
    """Provide two fresh databases. Django creates and drops their test copies."""
    prefix = f"bolt_suite_{secrets.token_hex(12)}"
    sources = [f"{prefix}_default", f"{prefix}_other"]
    targets = [f"test_{name}" for name in sources]
    with psycopg.connect(autocommit=True, **params) as admin, ExitStack() as cleanup:
        # With --noinput Django may drop a pre-existing test database.
        if admin.execute("SELECT 1 FROM pg_database WHERE datname = ANY(%s)", (sources + targets,)).fetchone():
            raise RuntimeError("Refusing to reuse an existing database")
        drop = sql.SQL("DROP DATABASE IF EXISTS {}")
        for name in sources:
            admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
            cleanup.callback(admin.execute, drop.format(sql.Identifier(name)))
        for name in targets:
            cleanup.callback(admin.execute, drop.format(sql.Identifier(name)))
        yield prefix


def environment(params, prefix, work, mode):
    """Pass connection details to libpq without exposing the DSN to runtests.py."""
    paths = [Path(__file__).resolve().parent]
    paths.extend(Path(p).resolve() for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p)
    env = {key: os.environ[key] for key in ("PATH", "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH") if key in os.environ}
    params = params.copy()
    params.pop("dbname", None)
    for key in ("host", "port", "user", "password"):
        name = "PG" + key.upper()
        env[name] = params.pop(key, os.environ.get(name, ""))
    return {
        **env,
        "HOME": str(work / "home"),
        "TMPDIR": str(work / "tmp"),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PYTHONPATH": os.pathsep.join(map(str, paths)),
        "PYTHONHASHSEED": "0",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUNBUFFERED": "1",
        "OPENBLAS_NUM_THREADS": "1",
        "OMP_NUM_THREADS": "1",
        "RAYON_NUM_THREADS": "1",
        "BLACK_NUM_WORKERS": "1",
        "DJANGO_TEST_PROCESSES": "1",
        "PGDATABASE": f"{prefix}_default",
        "BOLT_SUITE_PREFIX": prefix,
        "BOLT_SUITE_OPTIONS": json.dumps(params),
        "BOLT_SUITE_MODE": mode,
        "BOLT_SUITE_RESULT": str(work / "result.json"),
    }


def run(tests, params, labels, mode):
    print(f"Running Django tests ({mode})", flush=True)
    command = [
        sys.executable,
        "runtests.py",
        "--settings=django_orm_suite_settings",
        "--parallel=1",
        "--noinput",
        *labels,
    ]
    with TemporaryDirectory() as directory, databases(params) as prefix:
        work = Path(directory)
        (work / "home").mkdir()
        (work / "tmp").mkdir()
        # Neither run inherits files created by tests in the other run.
        source = shutil.copytree(tests.parent, work / tests.parent.name, symlinks=True)
        env = environment(params, prefix, work, mode)
        subprocess.run(command, cwd=source / "tests", env=env, check=True)
        result = json.loads(Path(env["BOLT_SUITE_RESULT"]).read_text())
        if any(bool(result.get(key)) != (mode == "candidate") for key in ("sql", "fixture_sql")):
            raise RuntimeError(f"Unexpected SQL coverage in the {mode} report")
        return result


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, allow_abbrev=False, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--report", type=Path, help="Write matched test outcomes and SQL counts")
    parser.add_argument("labels", nargs="*", help="Optional dotted Django test labels")
    args = parser.parse_args()
    if any(not part.isidentifier() for label in args.labels for part in label.split(".")):
        parser.error("Use dotted Django test labels")
    if not (dsn := os.environ.get("DJANGO_BOLT_TEST_POSTGRES_DSN")):
        parser.error("Set DJANGO_BOLT_TEST_POSTGRES_DSN")
    try:
        params = conninfo_to_dict(dsn)
    except psycopg.ProgrammingError:
        # libpq parse errors may include parts of the connection string.
        parser.error("Invalid DJANGO_BOLT_TEST_POSTGRES_DSN")
    with TemporaryDirectory() as directory:
        tests = parity.upstream_tests(directory, full=True)
        stock = run(tests, params, args.labels, "stock")
        candidate = run(tests, params, args.labels, "candidate")
    parity.verify_outcomes(stock["outcomes"], candidate["outcomes"])
    if args.report:
        candidate["labels"] = args.labels
        args.report.write_text(json.dumps(candidate, indent=2, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
