"""Exercise the full upstream launcher without a PostgreSQL server."""

from __future__ import annotations

import json
import sys
import unittest
from contextlib import nullcontext
from importlib import import_module
from pathlib import Path
from unittest.mock import Mock

import pytest


@pytest.fixture
def suite(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    return import_module("scripts.django_orm_suite")


@pytest.fixture
def admin(suite, monkeypatch):
    connection = Mock()
    connection.execute.return_value.fetchone.return_value = None
    monkeypatch.setattr(suite.psycopg, "connect", Mock(return_value=nullcontext(connection)))
    monkeypatch.setattr(suite.secrets, "token_hex", lambda _size: "abc")
    return connection


def test_preflight_refuses_existing_source_or_test_database(suite, admin):
    admin.execute.return_value.fetchone.return_value = (1,)
    with pytest.raises(RuntimeError, match="Refusing to reuse"), suite.databases({}):
        pytest.fail("Database collision")
    admin.execute.assert_called_once()
    assert set(admin.execute.call_args.args[1][0]) == {
        "bolt_suite_abc_default",
        "bolt_suite_abc_other",
        "test_bolt_suite_abc_default",
        "test_bolt_suite_abc_other",
    }


def test_cleanup_only_drops_sources_successfully_created(suite, admin):
    admin.execute.side_effect = [admin.execute.return_value, None, RuntimeError("create failed"), None]
    with pytest.raises(RuntimeError, match="create failed"), suite.databases({}):
        pytest.fail("Incomplete setup")
    assert [call.args[0].as_string() for call in admin.execute.call_args_list[1:]] == [
        'CREATE DATABASE "bolt_suite_abc_default"',
        'CREATE DATABASE "bolt_suite_abc_other"',
        'DROP DATABASE IF EXISTS "bolt_suite_abc_default"',
    ]


@pytest.mark.parametrize("labels", [[], ["async.test_async_queryset"]])
def test_run_uses_pristine_django_discovery_and_private_databases(suite, admin, monkeypatch, tmp_path, labels):
    tests = tmp_path / "tests"
    tests.mkdir()
    original = tests / "runtests.py"
    original.write_text("unchanged")
    (tmp_path / "docs").mkdir()
    dsn = "dbname=existing user=agent password=secret host=/tmp sslmode=prefer"

    def run(command, *, cwd, env, check):
        assert check and command == [
            sys.executable,
            "runtests.py",
            "--settings=django_orm_suite_settings",
            "--parallel=1",
            "--noinput",
            *labels,
        ]
        assert env["PGDATABASE"] == "bolt_suite_abc_default"
        assert env["BOLT_SUITE_MODE"] == "candidate"
        assert env["PGPASSWORD"] == "secret"
        assert json.loads(env["BOLT_SUITE_OPTIONS"]) == {"sslmode": "prefer"}
        assert "DJANGO_BOLT_TEST_POSTGRES_DSN" not in env
        assert (cwd / "runtests.py").read_text() == "unchanged"
        assert (cwd.parent / "docs").is_dir()
        (cwd / "runtests.py").write_text("mutated in child")
        raise RuntimeError("child failed")

    monkeypatch.setattr(suite.subprocess, "run", run)
    with pytest.raises(RuntimeError, match="child failed"):
        suite.run(tests, suite.conninfo_to_dict(dsn), labels, "candidate")
    assert original.read_text() == "unchanged"
    assert {call.args[0].as_string() for call in admin.execute.call_args_list[3:]} == {
        f'DROP DATABASE IF EXISTS "{prefix}bolt_suite_abc_{alias}"'
        for alias in ("default", "other")
        for prefix in ("", "test_")
    }


@pytest.mark.parametrize("failure", ["no_sql", "independent", "fallback", "unexpected_success"])
def test_candidate_cannot_publish_a_failed_check(suite, monkeypatch, tmp_path, failure):
    report = tmp_path / "result.json"
    monkeypatch.setenv("BOLT_SUITE_MODE", "candidate")
    monkeypatch.setenv("BOLT_SUITE_RESULT", str(report))
    monkeypatch.setattr(suite.apps, "is_installed", lambda name: name == "django_bolt.orm")

    class Case(unittest.TestCase):
        def test_case(self):
            pass

    if failure == "unexpected_success":
        Case.test_case = unittest.expectedFailure(Case.test_case)
    runner = suite.SuiteRunner(verbosity=0)
    tests = unittest.TestSuite([Case("test_case")])
    result = runner.run_suite(tests)
    if failure == "unexpected_success":
        assert runner.suite_result(tests, result)
    else:
        if failure == "independent":
            runner.coverage.independent = 1
        elif failure == "fallback":
            runner.coverage.fallbacks["case"] = 1
        error = {"no_sql": "No native statement", "independent": "bypassed", "fallback": "delegated"}
        with pytest.raises(RuntimeError, match=error[failure]):
            runner.suite_result(tests, result)
    assert not report.exists()


def test_missing_candidate_observer_cannot_pass(suite, admin, monkeypatch, tmp_path):
    tests = tmp_path / "tests"
    tests.mkdir()

    def unobserved(command, *, cwd, env, check):
        Path(env["BOLT_SUITE_RESULT"]).write_text('{"outcomes": {}}')

    monkeypatch.setattr(suite.subprocess, "run", unobserved)
    with pytest.raises(RuntimeError, match="SQL coverage"):
        suite.run(tests, {}, [], "candidate")


def test_malformed_dsn_does_not_expose_credentials(suite, monkeypatch, capsys):
    monkeypatch.setenv("DJANGO_BOLT_TEST_POSTGRES_DSN", "user:secret@example/db")
    monkeypatch.setattr(sys, "argv", ["django_orm_suite.py"])
    with pytest.raises(SystemExit):
        suite.main()
    error = capsys.readouterr().err
    assert "Invalid DJANGO_BOLT_TEST_POSTGRES_DSN" in error and "secret" not in error


def test_full_run_rejects_skip_drift_before_writing_report(suite, monkeypatch, tmp_path):
    report = tmp_path / "report.json"
    monkeypatch.setenv("DJANGO_BOLT_TEST_POSTGRES_DSN", "dbname=unused")
    monkeypatch.setattr(sys, "argv", ["django_orm_suite.py", "--report", str(report)])
    monkeypatch.setattr(suite.parity, "upstream_tests", Mock(return_value=tmp_path))

    def run(tests, params, labels, mode):
        assert not labels
        return {"outcomes": {"count": 1, "skipped": ["case"], "skip_reasons": [f"case ({mode})"]}}

    monkeypatch.setattr(suite, "run", run)
    with pytest.raises(RuntimeError, match="skip_reasons differ"):
        suite.main()
    assert suite.parity.upstream_tests.call_args.kwargs == {"full": True}
    assert not report.exists()
