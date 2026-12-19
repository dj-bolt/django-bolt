"""Exercise the upstream coverage gates without a running PostgreSQL server."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import inspect
import json
import unittest
from functools import wraps
from pathlib import Path
from types import FunctionType, SimpleNamespace
from unittest.mock import Mock

import pytest
from django.core.exceptions import EmptyResultSet
from django.db import models
from django.db.backends.utils import CursorWrapper
from django.db.models.sql.constants import SINGLE

from django_bolt import _orm_aggregates, _orm_compiler, _orm_intercept, _orm_native, _orm_resolved, async_orm

from . import test_orm_resolved_functions as functions
from .test_orm_differential import Item

postgres = functions.postgres


def script(name):
    path = Path(__file__).resolve().parents[2] / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


parity = script("django_orm_parity")
combinations = script("django_orm_combinations")


@pytest.mark.parametrize(
    "sql",
    ["SELECT\n1", "/* comment */ SELECT 1", "TABLE sample", "MERGE INTO sample", "BEGIN; SELECT 1", b"SELECT 1"],
)
def test_unknown_submissions_are_never_ignored(sql):
    trace = parity.NativeSQL()
    submit = inspect.unwrap(async_orm._Statement.execute).__code__
    assert trace.record(submit, None, {"self": object(), "sql": sql}) == "unmatched"


@pytest.mark.parametrize(
    "sql",
    ["BEGIN", "ROLLBACK TO SAVEPOINT bolt_sp_1", 'FETCH FORWARD 20 FROM "_bolt_curs_1"', 'CLOSE "_bolt_tx_0"'],
)
def test_driver_control_does_not_require_a_query(sql):
    trace = parity.NativeSQL()
    submit = inspect.unwrap(async_orm._Statement.execute).__code__
    assert trace.record(submit, None, {"self": object(), "sql": sql}) is None


def test_equal_sql_and_unrelated_completions_cannot_satisfy_a_native_match():
    trace = parity.NativeSQL()
    sql = "SELECT %s"
    other = sql.encode().decode()
    assert sql == other and sql is not other
    submit = inspect.unwrap(async_orm._Statement.execute).__code__
    wait = async_orm._Statement.wait.__code__
    statement = object()
    trace.record(_orm_resolved.compile_statement.__code__, (sql, (1,)), {})
    assert trace.record(submit, None, {"self": object(), "sql": other}) == "unmatched"
    assert trace.record(submit, None, {"self": statement, "sql": sql}) == "worker"
    assert trace.record(wait, None, {"self": object()}) is None
    assert trace.record(wait, None, {"self": statement}) == "worker"
    assert trace.record(submit, None, {"self": object(), "sql": sql}) == "unmatched"


@pytest.mark.asyncio
@pytest.mark.parametrize("cursor", [False, True])
async def test_only_presend_stale_retries_keep_a_read_origin(postgres, monkeypatch, cursor):
    kinds = SimpleNamespace(ROWS=1, SERVER_ERROR=2, CONNECTION_ERROR=3, STALE=4, CANCEL_SENT=5)
    monkeypatch.setattr(async_orm, "_Libpq", kinds)
    coverage = parity.StatementCoverage()
    coverage.test = unittest.TestCase()
    loop = asyncio.get_running_loop()
    stale = (kinds.STALE, None, "closed before send")
    rows = (kinds.ROWS, None, [(1,)])
    results = iter((stale, stale, rows, rows))

    def queue(sql, params, statement):
        loop.call_soon(async_orm._deliver, statement, next(results), None)
        return True

    pool = SimpleNamespace(database=postgres.Database, pipeline_depth=1, finished=lambda *_: None)
    link = SimpleNamespace(
        database=postgres.Database,
        pool=pool,
        create_future=loop.create_future,
        native=None,
        binding=None,
        bind_and_send=queue,
        cursors=0,
        in_flight=1,
    )
    pool._available = lambda _: link
    read = async_orm._Pool.declare if cursor else async_orm._Pool.fetch
    with coverage.monitor():
        compiler = Item.objects.all().query.get_compiler(connection=postgres)
        sql, params = _orm_resolved.compile_statement(compiler)
        await read(pool, postgres, sql, tuple(params))
        assert coverage.sent == {"resolved": 3}
        assert coverage.completed == {"resolved": 1}
        assert parity.sql_totals(coverage)["loop_stale_retries"] == 2
        assert coverage.sql_by_test == {coverage.test.id(): {"loop_submitted": 3}}
        coverage.verify()
        # A new operation cannot reuse an already-consumed grant.
        await read(pool, postgres, sql, tuple(params))
    assert coverage.sent == {"resolved": 3, "unmatched": 1}
    with pytest.raises(RuntimeError, match="Missing native SQL"):
        coverage.verify()


@pytest.mark.parametrize(
    "case",
    [
        "server_error",
        "lost_response",
        "unrelated",
        "abandoned",
        "cancelled",
        "different_sql",
        "different_read",
        "non_read",
        "unmatched",
    ],
)
def test_stale_retry_requires_the_same_live_read_and_sql(monkeypatch, case):
    kinds = SimpleNamespace(SERVER_ERROR=2, CONNECTION_ERROR=3, STALE=4)
    monkeypatch.setattr(async_orm, "_Libpq", kinds)
    trace = parity.NativeSQL()
    submit = inspect.unwrap(async_orm._Statement.execute).__code__
    deliver = async_orm._deliver.__code__
    sql = "SELECT %s"
    if case != "unmatched":
        trace.record(_orm_resolved.compile_statement.__code__, (sql, (1,)), {})

    def read(first):
        statement = SimpleNamespace(
            abandoned=case == "abandoned", waiter=SimpleNamespace(cancelled=lambda: case == "cancelled")
        )
        if first:
            expected = "unmatched" if case == "unmatched" else "worker"
            assert trace.record(submit, None, {"self": statement, "sql": sql}) == expected
            kind = {"server_error": kinds.SERVER_ERROR, "lost_response": kinds.CONNECTION_ERROR}.get(case, kinds.STALE)
            owner = object() if case == "unrelated" else statement
            trace.record(deliver, None, {"statement": owner, "result": (kind, None, None)})
            if case == "different_read":
                return
        statement = object()
        query = sql.encode().decode() if case == "different_sql" else sql
        assert trace.record(submit, None, {"self": statement, "sql": query}) == "unmatched"

    if case != "non_read":
        trace.readers = {read.__code__}
    read(True)
    if case == "different_read":
        read(False)
    assert trace.stale_retries == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("leased", [False, True])
async def test_cursor_declaration_keeps_the_original_select(postgres, monkeypatch, leased):
    coverage = parity.StatementCoverage()
    coverage.test = unittest.TestCase()
    monkeypatch.setattr(async_orm, "_Libpq", SimpleNamespace(ROWS=1))

    def ready():
        waiter = asyncio.get_running_loop().create_future()
        waiter.set_result((1, None, []))
        return waiter

    link = SimpleNamespace(native=None, database=None, create_future=ready, binding=None, bind_and_send=lambda *_: True)

    async def session(sql, params):
        statement = async_orm._Statement(link)
        statement.execute(sql, tuple(params))
        await statement.wait()

    with coverage.monitor():
        compiler = Item.objects.all().query.get_compiler(connection=postgres)
        sql, params = _orm_resolved.compile_statement(compiler)
        if leased:
            tx = SimpleNamespace(_check=lambda: None, _session=session, orm_pool=SimpleNamespace(_cursors=set()))
            await async_orm._TransactionCursor(SimpleNamespace(_tx=tx)).declare(sql, params)
        else:
            statement = async_orm._Declare(link, "_bolt_curs_1")
            statement.execute(sql, tuple(params))
            await statement.wait()
    assert coverage.sent == coverage.completed == {"resolved": 1}
    coverage.verify()


@pytest.mark.parametrize("enabled", [True, False])
def test_local_orm_statements_are_separate_from_independent_django_queries(postgres, monkeypatch, enabled):
    monkeypatch.setattr(_orm_native, "enabled", enabled)
    coverage = parity.StatementCoverage()
    coverage.test = unittest.TestCase()
    cursor = CursorWrapper(Mock(), postgres)
    cursor.cursor.fetchone.return_value = None
    monkeypatch.setattr(postgres, "cursor", lambda: cursor)

    def compiler():
        return Item.objects.filter(label="hello").query.get_compiler(connection=postgres)

    execute = inspect.unwrap(type(compiler()).execute_sql)
    with coverage.monitor():
        compiler().as_sql()
        execute(compiler(), SINGLE)
        cursor.execute("SELECT 1")
        execute(_orm_intercept._Execution(compiler(), False, local=True), SINGLE)
    assert coverage.independent == 1
    assert not coverage.sent
    assert coverage.local == ({"worker": 1} if enabled else {"unmatched": 1})
    assert coverage.fallbacks.total() == coverage.misses.total() == int(not enabled)


@pytest.mark.parametrize("instrumented", [False, True])
def test_cursor_decorators_do_not_hide_orm_calls(postgres, monkeypatch, instrumented):
    """APM tools can leave a shared, variadic decorator on Django's cursor."""
    original = CursorWrapper.execute

    def trace(self, sql, params):
        return original(self, sql, params)

    def decorate(fn):
        @wraps(fn)
        def wrapped(*args, **kwargs):
            return (trace if instrumented else fn)(*args, **kwargs)

        return wrapped

    monkeypatch.setattr(CursorWrapper, "execute", decorate(original))
    coverage = parity.StatementCoverage()
    coverage.test = unittest.TestCase()
    cursor = CursorWrapper(Mock(), postgres)
    cursor.cursor.fetchone.return_value = None
    monkeypatch.setattr(postgres, "cursor", lambda: cursor)
    compiler = Item.objects.all().query.get_compiler(connection=postgres)
    execute = inspect.unwrap(type(compiler).execute_sql)
    with coverage.monitor():
        if not instrumented:
            # Other instrumented methods can use the same wrapper code.
            decorate(lambda: None)()
        cursor.execute("SELECT 1", ())
        execute(compiler, SINGLE)
        execute(_orm_intercept._Execution(compiler, False, local=True), SINGLE)
    assert coverage.independent == 1
    assert coverage.local == {"worker": 1}
    assert coverage.local_completed == 1
    with pytest.raises(RuntimeError, match="bypassed interception"):
        coverage.verify(owned=True, writes=True)


@pytest.mark.parametrize("inline", [False, True])
def test_application_hook_inspecting_or_embedding_a_django_query(postgres, monkeypatch, inline):
    class Projection(models.Func):
        function = "LOWER"

        def as_sql(self, compiler, connection, **kwargs):
            query = Item.objects.filter(pk=1).values("label")[:1].query
            if inline:
                sql, params = query.get_compiler(connection=connection).as_sql()
                return f"({sql})", params
            str(query)
            return super().as_sql(compiler, connection, **kwargs)

    coverage = parity.StatementCoverage()
    coverage.test = unittest.TestCase()
    cursor = CursorWrapper(Mock(), postgres)
    cursor.cursor.fetchone.return_value = None
    monkeypatch.setattr(postgres, "cursor", lambda: cursor)
    compiler = Item.objects.annotate(projected=Projection("label")).query.get_compiler(connection=postgres)
    execute = inspect.unwrap(type(compiler).execute_sql)
    with coverage.monitor():
        execute(_orm_intercept._Execution(compiler, False, local=True), SINGLE)
    assert coverage.local == {"extension": 1}
    assert coverage.fallbacks.total() == int(inline)
    if inline:
        with pytest.raises(RuntimeError, match="delegated SQL compilation"):
            coverage.verify(owned=True)
    else:
        coverage.verify(owned=True)


def test_hook_embedding_django_sql_with_params_is_counted(postgres):
    inner = Item.objects.filter(pk=1).values("label")[:1].query
    stock_sql = inspect.unwrap(type(inner).sql_with_params)

    class Projection(models.Func):
        def as_sql(self, compiler, connection, **kwargs):
            sql, params = stock_sql(inner)
            return f"({sql})", params

    coverage = parity.StatementCoverage()
    coverage.test = unittest.TestCase()
    compiler = Item.objects.annotate(projected=Projection("label")).query.get_compiler(connection=postgres)
    with coverage.monitor():
        stock_sql(inner)
        assert not coverage.fallbacks
        assert _orm_resolved.compile_statement(compiler, extensions=True) is not None
    assert coverage.fallbacks.total() == 1
    with pytest.raises(RuntimeError, match="delegated SQL compilation"):
        coverage.verify()


@pytest.mark.parametrize("step", ["setup_query", "get_select", "compile"])
def test_direct_compiler_steps_on_empty_queries_are_counted(postgres, step):
    def invoke(method, args):
        return method(*args)

    # Simulate a Bolt helper calling Django directly, without installing a
    # hook on the compiler methods that the monitor needs to observe.
    delegated = FunctionType(invoke.__code__, vars(_orm_resolved))
    coverage = parity.StatementCoverage()
    coverage.test = unittest.TestCase()
    query = Item.objects.none().values("label").query
    args = (query.select[0],) if step == "compile" else ()
    with coverage.monitor():
        invoke(getattr(query.clone().get_compiler(connection=postgres), step), args)
        assert not coverage.fallbacks
        delegated(getattr(query.clone().get_compiler(connection=postgres), step), args)
    assert coverage.fallbacks == {(coverage.test.id(), _orm_resolved.__name__, "invoke"): 1}
    with pytest.raises(RuntimeError, match="delegated SQL compilation"):
        coverage.verify()


def test_cached_predicates_are_counted_even_without_statement_submission(postgres):
    cache = _orm_compiler.SelectCache()
    cache.compile(Item.objects.filter(label="first").query.get_compiler(connection=postgres))
    coverage = parity.StatementCoverage()
    coverage.test = unittest.TestCase()
    empty = Item.objects.filter(pk__in=[])
    annotated = empty.annotate(n=models.Count("label"))
    build = Mock(side_effect=AssertionError("the empty predicate must short-circuit compilation"))
    with coverage.monitor():
        cache.compile(Item.objects.filter(label="second").query.get_compiler(connection=postgres))
        with pytest.raises(EmptyResultSet):
            cache.compile(empty.query.get_compiler(connection=postgres))
        with pytest.raises(EmptyResultSet):
            cache.scalar(empty.query.get_compiler(connection=postgres), exists=True, build=build)
        with pytest.raises(EmptyResultSet):
            cache.compile(annotated.query.get_compiler(connection=postgres))
        compiler = empty.query.get_compiler(connection=postgres)
        assert _orm_aggregates.compile_summary(cache, compiler, (), {"n": models.Count("label")}, build) is None
    test = coverage.test.id()
    assert coverage.fallbacks == {
        (test, _orm_compiler.__name__, "compile"): 2,
        (test, _orm_compiler.__name__, "scalar"): 1,
        (test, _orm_aggregates.__name__, "compile_annotations"): 1,
        (test, _orm_aggregates.__name__, "compile_summary"): 1,
    }
    with pytest.raises(RuntimeError, match="delegated SQL compilation"):
        coverage.verify()


@pytest.mark.parametrize("mode", ["execute", "bypass", "reject"])
def test_only_owned_mode_accepts_successful_local_statements_alone(postgres, monkeypatch, mode):
    coverage = parity.StatementCoverage()
    coverage.test = unittest.TestCase()
    cursor = CursorWrapper(Mock(), postgres)
    cursor.cursor.fetchone.return_value = None
    monkeypatch.setattr(postgres, "cursor", lambda: cursor)
    compiler = Item.objects.all().query.get_compiler(connection=postgres)
    execute = inspect.unwrap(type(compiler).execute_sql)
    bridge = _orm_intercept._Execution(compiler, False, local=True)
    with coverage.monitor():
        if mode == "reject":
            cursor.cursor.execute.side_effect = ValueError("rejected")
            with pytest.raises(ValueError, match="rejected"):
                execute(bridge, SINGLE)
        elif mode == "bypass":
            with postgres.execute_wrapper(lambda *_: None):
                execute(bridge, SINGLE)
        else:
            execute(bridge, SINGLE)
    assert coverage.local == {"worker": 1}
    with pytest.raises(RuntimeError, match="No native statement completed on the loop"):
        coverage.verify()
    if mode == "execute":
        coverage.verify(owned=True)
    else:
        with pytest.raises(RuntimeError, match="No native statement completed"):
            coverage.verify(owned=True)


@pytest.mark.parametrize("rewrite", [True, False])
def test_execute_wrapper_rewrites_are_separate_from_native_and_raw_completions(postgres, monkeypatch, rewrite):
    coverage = parity.StatementCoverage()
    coverage.test = unittest.TestCase()
    cursor = CursorWrapper(Mock(), postgres)
    cursor.cursor.fetchone.return_value = None
    monkeypatch.setattr(postgres, "cursor", lambda: cursor)
    compiler = Item.objects.all().query.get_compiler(connection=postgres)
    execute = inspect.unwrap(type(compiler).execute_sql)
    nested = False

    def wrap(forward, sql, params, many, context):
        nonlocal nested
        if nested:
            return forward(sql, params, many, context)
        # Even the same cursor and original SQL object must not let this
        # independent raw call stand in for the intercepted ORM statement.
        nested = True
        context["cursor"].execute(sql, params)
        nested = False
        if rewrite:
            return forward(f"/* My comment */ {sql}", params, many, context)
        return None

    with coverage.monitor(), postgres.execute_wrapper(wrap):
        execute(_orm_intercept._Execution(compiler, False, local=True), SINGLE)
    assert cursor.cursor.execute.call_count == 1 + int(rewrite)
    assert coverage.local == {"worker": 1}
    assert coverage.local_completed == 0
    assert coverage.local_rewritten_completed == int(rewrite)
    assert not coverage.local_pending
    assert not coverage.fallbacks
    with pytest.raises(RuntimeError, match="No native statement completed"):
        coverage.verify(owned=True, writes=True)


@pytest.mark.parametrize("mode", ["inspect", "replace", "rejected"])
def test_execute_wrapper_delegation_requires_forwarding_the_compiled_sql(postgres, monkeypatch, mode):
    coverage = parity.StatementCoverage()
    coverage.test = unittest.TestCase()
    cursor = CursorWrapper(Mock(), postgres)
    cursor.cursor.fetchone.return_value = None
    monkeypatch.setattr(postgres, "cursor", lambda: cursor)

    def run():
        compiler = Item.objects.filter(pk=1).query.get_compiler(connection=postgres)
        execute = inspect.unwrap(type(compiler).execute_sql)
        execute(_orm_intercept._Execution(compiler, False, local=True), SINGLE)

    def wrap(forward, sql, params, many, context):
        other = Item.objects.filter(pk=2).query.get_compiler(connection=postgres)
        replacement, other_params = other.as_sql()
        if mode == "inspect":
            return forward(sql, params, many, context)
        return forward(replacement, other_params, many, context)

    with coverage.monitor():
        run()
        with postgres.execute_wrapper(wrap):
            if mode == "rejected":
                cursor.cursor.execute.side_effect = ValueError("rejected")
                with pytest.raises(ValueError, match="rejected"):
                    run()
            else:
                run()
    assert coverage.local == {"worker": 2}
    assert coverage.local_completed == (2 if mode == "inspect" else 1)
    assert coverage.local_rewritten_completed == int(mode == "replace")
    if mode == "inspect":
        coverage.verify(owned=True, writes=True)
    else:
        assert coverage.fallbacks.total() == 1
        with pytest.raises(RuntimeError, match="delegated SQL compilation.*execute_wrapper"):
            coverage.verify(owned=True, writes=True)


@pytest.mark.parametrize("case", ["ordinary", "fixture_bypass", "no_body_sql"])
def test_full_suite_tracks_fixtures_separately(postgres, monkeypatch, case):
    coverage = parity.StatementCoverage(include_fixtures=True)
    cursor = CursorWrapper(Mock(), postgres)
    cursor.cursor.fetchone.return_value = None
    monkeypatch.setattr(postgres, "cursor", lambda: cursor)

    def query(*, bypass=False):
        compiler = Item.objects.all().query.get_compiler(connection=postgres)
        execute = inspect.unwrap(type(compiler).execute_sql)
        owner = compiler if bypass else _orm_intercept._Execution(compiler, False, local=True)
        execute(owner, SINGLE)

    class Cases(unittest.TestCase):
        @classmethod
        def setUpClass(cls):
            query()

        def setUp(self):
            query()

        def test_item(self):
            if case != "no_body_sql":
                query()

        def tearDown(self):
            query(bypass=case == "fixture_bypass")

        @classmethod
        def tearDownClass(cls):
            query()

    with coverage.monitor():
        result = unittest.TestResult()
        unittest.defaultTestLoader.loadTestsFromTestCase(Cases).run(result)
        assert result.wasSuccessful(), result.errors
    if case == "fixture_bypass":
        assert coverage.independent == 0
        assert coverage.fixtures.independent == 1
        with pytest.raises(RuntimeError, match="bypassed.*tearDown"):
            coverage.verify(owned=True, writes=True)
    elif case == "no_body_sql":
        assert coverage.fixtures.local_completed == 4
        with pytest.raises(RuntimeError, match="No native statement"):
            coverage.verify(owned=True, writes=True)
    else:
        coverage.verify(owned=True, writes=True)
        report = parity.report_data({}, coverage, ["suite"])
        assert report["sql"]["local_submitted"] == {"worker": 1}
        assert report["sql"]["local_completed"] == 1
        assert report["fixture_sql"]["local_submitted"] == {"worker": 4}
        assert report["fixture_sql"]["local_completed"] == 4
        assert report["sql_by_test"] == {Cases("test_item").id(): {"local_submitted": 1}}


def test_owned_mode_requires_explicit_strict_checks_and_a_compatible_suite():
    flags = ["--compiler", "--writes", "--require-native"]
    for suite in ("--extra", "--extended", "--models", "--additional", "--postgres"):
        assert parity.parse_args(["--owned", suite, *flags]).owned
    assert parity.parse_args(["--owned", *flags]).owned
    for missing in flags:
        with pytest.raises(SystemExit, match="2"):
            parity.parse_args(["--owned", "--postgres", *(flag for flag in flags if flag != missing)])
    for suite in ("--transactions", "--native"):
        with pytest.raises(SystemExit, match="2"):
            parity.parse_args(["--owned", suite, *flags])


def test_skipped_fixture_keeps_both_unstarted_method_ids():
    class Fixture(unittest.TestCase):
        @classmethod
        def setUpClass(cls):
            raise unittest.SkipTest("fixture unavailable")

        def test_one(self):
            self.fail()

        def test_two(self):
            self.fail()

    suite = unittest.defaultTestLoader.loadTestsFromTestCase(Fixture)
    selected = [test.id() for test in suite]
    runner = parity.ParityRunner(verbosity=0)
    result = runner.run_suite(suite)
    assert runner.suite_result(suite, result) == 0
    assert runner.outcomes["selected"] == selected
    assert runner.outcomes["started"] == []
    assert runner.outcomes["count"] == 0
    assert len(runner.outcomes["skipped"]) == 1
    assert runner.outcomes["fixture_skips"] == runner.outcomes["skipped"]
    parity.verify_outcomes(runner.outcomes, runner.outcomes)


def test_same_skipped_test_with_different_reason_fails_parity():
    class Cases(unittest.TestCase):
        def test_skipped(self):
            self.skipTest(self.reason)

    def run(reason):
        runner = parity.ParityRunner(verbosity=0)
        case = Cases("test_skipped")
        case.reason = reason
        suite = unittest.TestSuite([case])
        result = runner.run_suite(suite)
        assert runner.suite_result(suite, result) == 0
        return runner.outcomes

    expected = run("unsupported backend")
    actual = run("missing fixture")
    assert expected["skipped"] == actual["skipped"]
    with pytest.raises(RuntimeError, match="skip_reasons"):
        parity.verify_outcomes(expected, actual)


def test_skip_comparison_preserves_subtest_parameters_across_processes():
    class Cases(unittest.TestCase):
        def test_items(self):
            with self.subTest(item=self.item, name=self.name):
                self.skipTest("unavailable")

    def run(item, name):
        runner = parity.ParityRunner(verbosity=0)
        case = Cases("test_items")
        case.item, case.name = item, name
        suite = unittest.TestSuite([case])
        result = runner.run_suite(suite)
        assert runner.suite_result(suite, result) == 0
        return runner.outcomes

    a, b = object(), object()
    expected = run(a, "0x1122")
    parity.verify_outcomes(expected, run(b, "0x1122"))
    with pytest.raises(RuntimeError, match="skip"):
        parity.verify_outcomes(expected, run(b, "0x2233"))
    with pytest.raises(RuntimeError, match="skip"):
        parity.verify_outcomes(expected, run(iter(()), "0x1122"))


def test_outcomes_detect_a_changed_expected_error_and_missing_subtests():
    class Cases(unittest.TestCase):
        error = ValueError

        @unittest.expectedFailure
        def test_error(self):
            raise self.error()

        def test_partial(self):
            for i in range(3):
                with self.subTest(i=i):
                    if i:
                        self.skipTest("unavailable")

    def run():
        runner = parity.ParityRunner(verbosity=0)
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(Cases)
        result = runner.run_suite(suite)
        assert runner.suite_result(suite, result) == 0
        return runner.outcomes

    expected = json.loads(json.dumps(run()))
    partial = Cases("test_partial").id()
    assert expected["subtest_passes"] == {partial: 1}
    assert expected["subtest_skips"] == {partial: 2}
    assert expected["passed"] == []
    parity.verify_outcomes(expected, run())
    with pytest.raises(RuntimeError, match="subtest_passes"):
        parity.verify_outcomes(expected, {**expected, "subtest_passes": {}})

    Cases.error = TypeError
    with pytest.raises(RuntimeError, match="failure_types"):
        parity.verify_outcomes(expected, run())


@pytest.mark.parametrize("direct_replay", [False, True])
@pytest.mark.parametrize(
    "failure",
    ["unmatched", "no_completion", "extra_submission", "wrong_renderer", "mixed", "wrong_terminal", "missing_compiler"],
)
def test_saved_combination_report_requires_matching_driver_trace(tmp_path, failure, direct_replay):
    report = tmp_path / "result.json"
    name = "filter/0/0/and/base"
    values = [[], 0, False, []]
    native = dict.fromkeys(combinations.TERMINALS, 1)
    digest = combinations.digest({name: {"values": values}})
    meta = {
        "source_sha256": hashlib.sha256(Path(combinations.__file__).read_bytes()).hexdigest(),
        "prefix": name,
        "queries": 1,
        "evaluations": 4,
        "control_sha256": digest,
        "candidate_sha256": digest,
        "native": native,
    }
    report.write_text(json.dumps(meta))
    stock = {"execute_thread": 1, "dispatch_thread": 1, "as_sql_thread": 1}
    django = {"values": values, "native": [{}] * 4, "traces": [stock] * 4}
    combinations.details(report, "django").write_text(json.dumps([name, django]))
    traces = [{"execute_loop": 1, "submit_compiled_loop": 1, "complete_compiled_loop": 1} for _ in range(3)]
    traces.append({"execute_loop": 1, "resolved_loop": 1, "submit_resolved_loop": 1, "complete_resolved_loop": 1})
    app = {"values": values, "native": [{method: 1} for method in native] + [{}], "traces": traces}
    if direct_replay:
        traces[3] = traces[0].copy()
        app["native"][3] = {"all": 1}
        native["all"] += 1
        report.write_text(json.dumps(meta))
    candidate = combinations.details(report, "app")
    candidate.write_text(json.dumps([name, app]))
    assert combinations.verify_file(report, require_native=True) == meta
    if failure == "unmatched":
        traces[1]["submit_unmatched_loop"] = traces[1].pop("submit_compiled_loop")
    elif failure == "no_completion":
        del traces[0]["complete_compiled_loop"]
    elif failure == "extra_submission":
        traces[2]["submit_compiled_loop"] += 1
    elif failure == "wrong_renderer":
        source, other = ("compiled", "resolved") if direct_replay else ("resolved", "compiled")
        traces[3][f"complete_{other}_loop"] = traces[3].pop(f"complete_{source}_loop")
    elif failure == "mixed":
        traces[3]["resolved_loop"] = 1
        if not direct_replay:
            app["native"][3] = {"all": 1}
            native["all"] += 1
    elif failure == "wrong_terminal":
        app["native"][3] = {"count": 1}
        native["count"] += 1
        native["all"] = 1
    elif direct_replay:
        app["native"][3] = {}
        native["all"] = 1
    else:
        del traces[3]["resolved_loop"]
    report.write_text(json.dumps(meta))
    candidate.write_text(json.dumps([name, app]))
    with pytest.raises(AssertionError):
        combinations.verify_file(report, require_native=True)


def test_unintercepted_orm_statement_fails_even_with_native_success(monkeypatch):
    monkeypatch.setattr(parity, "WRITES", True)
    coverage = parity.StatementCoverage()
    coverage.completed.update(resolved=3)
    coverage.sent.update(resolved=3)
    coverage.independent = 1
    coverage.independent_cases["app.ReadTest.test_all", "SQLCompiler"] = 1
    with pytest.raises(RuntimeError, match=r"bypassed interception.*app.ReadTest.test_all"):
        coverage.verify()


def test_json_report_retains_test_identities_and_submissions(tmp_path):
    file = tmp_path / "verified.json"
    args = parity.parse_args(["--compiler", "--require-native", "--writes", "--owned", "--report", str(file)])
    coverage = parity.StatementCoverage()
    coverage.sent.update(resolved=2)
    coverage.completed.update(resolved=1)
    coverage.local.update(worker=3)
    coverage.local_completed = 3
    outcomes = {"passed": ["app.Case.test_a", "app.Case.test_b"]}
    parity.save_report(args, outcomes, coverage)
    report = json.loads(file.read_text())
    assert report["flags"] == ["compiler", "owned", "require_native", "writes"]
    assert report["outcomes"] == outcomes
    assert report["sql"] == {
        "loop_submitted": {"resolved": 2},
        "loop_stale_retries": 0,
        "loop_completed": {"resolved": 1},
        "local_submitted": {"worker": 3},
        "local_completed": 3,
        "local_rewritten_completed": 0,
        "independent": 0,
        "django_compiler_calls": 0,
    }


def test_direct_compiler_inspection_is_reported_separately_from_executed_queries(postgres):
    coverage = parity.StatementCoverage(include_fixtures=True)

    def inspect_sql():
        return Item.objects.filter(pk=4).query.get_compiler(connection=postgres).as_sql()

    with coverage.monitor():
        sql, params = inspect_sql()
        coverage.test = unittest.TestCase()
        assert inspect_sql() == (sql, params)
        assert inspect_sql() == (sql, params)
    report = parity.report_data({}, coverage, ["suite"])
    caller = f"{__name__}.{inspect_sql.__qualname__}"
    assert report["as_sql_callers"] == {caller: 2}
    assert report["fixture_as_sql_callers"] == {caller: 1}
    assert report["sql_by_test"] == {}
    assert not coverage.fallbacks
    assert not coverage.fixtures.fallbacks
    with pytest.raises(RuntimeError, match="No native statement completed"):
        coverage.verify(owned=True, writes=True)


def test_compiler_site_report_distinguishes_tests_that_share_a_caller(postgres):
    coverage = parity.StatementCoverage(include_fixtures=True)

    def inspect_sql():
        return Item.objects.filter(pk=4).query.get_compiler(connection=postgres).as_sql()

    first, second = unittest.FunctionTestCase(inspect_sql), unittest.FunctionTestCase(lambda: None)
    with coverage.monitor():
        inspect_sql()
        coverage.test = first
        inspect_sql()
        inspect_sql()
        coverage.test = second
        inspect_sql()
    report = parity.report_data({}, coverage, ["suite"])
    caller = f"{__name__}.{inspect_sql.__qualname__}"
    assert report["as_sql_callers"] == {caller: 3}
    assert {row["case"]: row["calls"] for row in report["as_sql_sites"]} == {first.id(): 2, second.id(): 1}
    for site in report["as_sql_sites"] + report["fixture_as_sql_sites"]:
        assert site["caller"] == caller
        assert site["compiler"] == "SQLCompiler.as_sql"
    assert report["fixture_as_sql_sites"][0]["calls"] == 1
