"""Exercise the ORM dispatch monitor across Django's public cursor wrappers."""

from __future__ import annotations

import inspect
import unittest
from functools import wraps
from unittest.mock import Mock

import pytest
from django.db.backends.utils import CursorDebugWrapper, CursorWrapper
from django.db.models.sql.constants import SINGLE

from django_bolt import _orm_intercept, _orm_native_writes, _orm_writes

from . import test_orm_coverage_gates as gates
from .test_orm_differential import Item

postgres = gates.postgres


@pytest.fixture
def observed(postgres, monkeypatch, request):
    coverage = gates.parity.StatementCoverage()
    coverage.test = unittest.TestCase()
    cursor = getattr(request, "param", CursorWrapper)(Mock(), postgres)
    cursor.cursor.fetchone.return_value = None
    monkeypatch.setattr(postgres, "cursor", lambda: cursor)

    def run(*, bridged=True):
        compiler = Item.objects.filter(pk=1).order_by().query.get_compiler(connection=postgres)
        execute = inspect.unwrap(type(compiler).execute_sql)
        execute(_orm_intercept._Execution(compiler, False, local=True) if bridged else compiler, SINGLE)

    return coverage, cursor, run


@pytest.mark.parametrize("variadic", [False, True])
@pytest.mark.parametrize("observed", [CursorWrapper, CursorDebugWrapper], indirect=True)
def test_decorator_added_after_observation_starts_preserves_orm_origin(observed, monkeypatch, variadic):
    coverage, cursor, run = observed
    original = type(cursor).execute

    def forward(self, sql, params=None):
        return original(self, sql, params)

    @wraps(original)
    def decorated(*args, **kwargs):
        return forward(*args, **kwargs)

    with coverage.monitor():
        run()
        monkeypatch.setattr(type(cursor), "execute", decorated if variadic else forward)
        run(bridged=False)
        run()
        cursor.execute("SELECT 1")
    assert cursor.cursor.execute.call_count == 4
    assert coverage.independent == 1
    assert coverage.local == {"worker": 2}
    assert coverage.local_completed == 2
    with pytest.raises(RuntimeError, match="bypassed interception"):
        coverage.verify(owned=True, writes=True)


@pytest.mark.parametrize("empty", [True, False])
def test_orm_compilation_bypassing_the_bridge_fails_even_without_a_visible_cursor(
    observed, postgres, monkeypatch, empty
):
    coverage, cursor, run = observed
    original = type(cursor).execute

    def invoke(wrapper, statement, bindings):
        return original(wrapper, statement, bindings)

    @wraps(original)
    def instrumented(*args, **kwargs):
        return invoke(*args, **kwargs)

    with coverage.monitor():
        run()
        if empty:
            compiler = Item.objects.filter(pk__in=[]).query.get_compiler(connection=postgres)
            assert inspect.unwrap(type(compiler).execute_sql)(compiler, SINGLE) is None
        else:
            monkeypatch.setattr(type(cursor), "execute", instrumented)
            run(bridged=False)
    assert cursor.cursor.execute.call_count == (1 if empty else 2)
    assert coverage.local_completed == 1
    assert coverage.as_sql_callers.total() == 1
    assert gates.parity.sql_totals(coverage)["independent_compilations"] == 1
    with pytest.raises(RuntimeError, match="bypassed interception"):
        coverage.verify(owned=True, writes=True)


@pytest.mark.parametrize("bridged", [False, True])
@pytest.mark.parametrize("installed_first", [False, True])
def test_decorated_compiler_does_not_hide_empty_results(observed, postgres, monkeypatch, bridged, installed_first):
    coverage, cursor, run = observed
    compiler = Item.objects.filter(pk__in=[]).query.get_compiler(connection=postgres)
    execute = inspect.unwrap(type(compiler).execute_sql)
    original = type(compiler).as_sql

    def invoke(fn, args, kwargs):
        return fn(*args, **kwargs)

    def decorate(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            return invoke(fn, args, kwargs)

        return wrapper

    instrumented = decorate(original)
    if installed_first:
        with monkeypatch.context() as patch:
            patch.setattr(type(compiler), "as_sql", instrumented)
            coverage = gates.parity.StatementCoverage()
            coverage.test = unittest.TestCase()

    with coverage.monitor():
        run()
        monkeypatch.setattr(type(compiler), "as_sql", instrumented)
        decorate(lambda: None)()
        owner = _orm_intercept._Execution(compiler, False, local=True) if bridged else compiler
        assert execute(owner, SINGLE) is None
    assert cursor.cursor.execute.call_count == 1
    assert coverage.local_completed == 1
    assert coverage.as_sql_callers.total() == 1
    assert coverage.independent_compilations.total() == int(not bridged)
    assert coverage.fallbacks.total() == int(bridged)
    with pytest.raises(RuntimeError, match="delegated SQL compilation" if bridged else "bypassed interception"):
        coverage.verify(owned=True, writes=True)


@pytest.mark.parametrize("signature", ["conventional", "renamed", "variadic", "bound"])
@pytest.mark.parametrize("observed", [CursorWrapper, CursorDebugWrapper], indirect=True)
def test_decorator_helpers_count_only_the_forwarded_statement(observed, postgres, monkeypatch, signature):
    coverage, cursor, run = observed
    original = type(cursor).execute
    probe = type(cursor)(Mock(), postgres)

    def conventional(self, sql, params):
        return original(self, sql, params)

    def renamed(wrapper, statement, bindings):
        return original(wrapper, statement, bindings)

    def variadic(*args):
        return original(*args)

    def bound(wrapper, *args):
        return original(wrapper, *args)

    invoke = {"conventional": conventional, "renamed": renamed, "variadic": variadic, "bound": bound}[signature]

    @wraps(original)
    def instrumented(*args):
        wrapper, statement, bindings = args
        # A trace callback may issue a separate raw query on another cursor
        # or use the same cursor for SQL that compares equal.
        invoke(probe, statement, bindings)
        copy = statement.encode().decode()
        assert copy == statement and copy is not statement
        invoke(wrapper, copy, bindings)
        return invoke(*args)

    with coverage.monitor():
        monkeypatch.setattr(type(cursor), "execute", instrumented)
        run()
        run(bridged=False)
        cursor.execute("SELECT 1", ())
    assert cursor.cursor.execute.call_count == 6
    assert probe.cursor.execute.call_count == 3
    assert coverage.independent == 1
    assert coverage.local == {"worker": 1}
    assert coverage.local_completed == 1
    assert not coverage.misses


def test_manual_compiler_call_and_raw_execution_are_independent_of_bolt(observed, postgres):
    coverage, cursor, run = observed
    with coverage.monitor():
        run()
        compiler = Item.objects.filter(pk=2).query.get_compiler(connection=postgres)
        cursor.execute(*compiler.as_sql())
    assert cursor.cursor.execute.call_count == 2
    assert coverage.as_sql_callers.total() == 1
    assert coverage.local == {"worker": 1}
    assert coverage.independent == 0
    coverage.verify(owned=True, writes=True)


@pytest.mark.parametrize(
    "rewrite", ["copy", "prefix", "suffix", "inline", "subquery", "same_shape", "copied_params", "rejected"]
)
def test_execute_wrapper_cannot_hide_django_sql_by_rewriting_it(observed, postgres, rewrite):
    coverage, cursor, run = observed

    def wrapper(forward, sql, params, many, context):
        filters = {"pk": 2} if rewrite in ("same_shape", "copied_params") else {"label": "replacement"}
        other = Item.objects.filter(**filters).order_by().query.get_compiler(connection=postgres)
        replacement, values = other.as_sql()
        if rewrite in ("same_shape", "copied_params"):
            assert sql == replacement
        if rewrite == "copied_params":
            values = list(values)
        if rewrite == "copy":
            rewritten = replacement.encode().decode()
        elif rewrite == "suffix":
            rewritten = f"{replacement} /* traced */"
        elif rewrite == "inline":
            rewritten = replacement.replace("SELECT ", "SELECT /* traced */ ", 1)
        elif rewrite == "subquery":
            rewritten = f"SELECT * FROM ({replacement}) AS wrapped"
        else:
            rewritten = f"/* traced */ {replacement}"
        assert rewritten is not replacement
        return forward(rewritten, values, many, context)

    with coverage.monitor():
        run()
        with postgres.execute_wrapper(wrapper):
            if rewrite == "rejected":
                cursor.cursor.execute.side_effect = ValueError("rejected")
                with pytest.raises(ValueError, match="rejected"):
                    run()
            else:
                run()
    assert coverage.local == {"worker": 2}
    assert coverage.local_completed == 1
    assert coverage.local_rewritten_completed == int(rewrite != "rejected")
    assert coverage.fallbacks.total() == 1
    with pytest.raises(RuntimeError, match="delegated SQL compilation"):
        coverage.verify(owned=True, writes=True)


@pytest.mark.parametrize("inspect_only", ["unrelated", "same_shape", "shorter", "comment", "copied_params"])
def test_rewriting_the_original_after_inspection_is_allowed(observed, postgres, inspect_only):
    coverage, _, run = observed

    def wrapper(forward, sql, params, many, context):
        filters = {"same_shape": {"pk": 2}, "copied_params": {"pk": 2}, "shorter": {}}
        qs = Item.objects.filter(**filters.get(inspect_only, {"label": "value"})).order_by()
        other = qs.query.get_compiler(connection=postgres)
        inspected, _ = other.as_sql()
        if inspect_only == "shorter":
            assert inspected in sql
        if inspect_only in ("same_shape", "copied_params"):
            assert inspected == sql
        if inspect_only == "comment":
            return forward(f"/* {inspected} */ {sql}", params, many, context)
        if inspect_only == "copied_params":
            params = list(params)
        return forward(f"/* traced */ {sql}", params, many, context)

    with coverage.monitor():
        run()
        with postgres.execute_wrapper(wrapper):
            run()
    assert coverage.local == {"worker": 2}
    assert coverage.local_completed == coverage.local_rewritten_completed == 1
    assert coverage.as_sql_callers.total() == 1
    coverage.verify(owned=True, writes=True)


def test_wrapper_repeating_an_execution_does_not_create_submissions(observed, postgres):
    coverage, cursor, run = observed

    def wrapper(forward, sql, params, many, context):
        forward(sql, params, many, context)
        forward(sql, params, many, context)
        return forward(sql, params, many, context)

    with coverage.monitor(), postgres.execute_wrapper(wrapper):
        run()
    assert cursor.cursor.execute.call_count == 3
    assert coverage.local == {"worker": 1}
    assert coverage.local_completed == 1
    assert coverage.local_rewritten_completed == 0
    assert gates.parity.sql_totals(coverage)["local_repeated_completed"] == 2
    coverage.verify(owned=True, writes=True)


def test_bound_update_retry_on_owner_is_tracked_separately_from_raw_sql(postgres, monkeypatch):
    coverage = gates.parity.StatementCoverage()
    coverage.test = unittest.TestCase()
    cursor = CursorWrapper(Mock(rowcount=1), postgres)
    monkeypatch.setattr(postgres, "cursor", lambda: cursor)
    monkeypatch.setattr(_orm_writes, "connections", {postgres.alias: postgres})
    sql, params = "UPDATE item SET rank = %s WHERE uid = %s", (7, 1)
    # The command was compiled before a connection receiver required Django's cursor.
    coverage.trace.record(_orm_native_writes.compile_update.__code__, (sql, params), {})
    with coverage.monitor():
        cursor.execute(sql, params)  # Raw execution must not consume the ORM origin.
        retry = inspect.unwrap(_orm_writes._execute_bound_update)
        assert retry(postgres.alias, sql, params) == 1
    assert cursor.cursor.execute.call_count == 2
    assert coverage.local == {"update": 1}
    assert coverage.local_completed == 1
    coverage.verify(owned=True, writes=True)
