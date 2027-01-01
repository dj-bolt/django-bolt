"""Compare composed QuerySets on a small PostgreSQL graph with independent Django processes.

Set DJANGO_BOLT_TEST_POSTGRES_DSN to a PostgreSQL server with CREATEDB permission.
Use a Python environment with the Bolt extension, Django and psycopg installed.

    python scripts/django_orm_combinations.py /tmp/client.json --require-native
    python scripts/django_orm_combinations.py /tmp/server.json --require-native --server-binding
    python scripts/django_orm_combinations.py /tmp/server.json --verify --require-native

The two subprocesses create and drop separate random databases. Each evaluates
the same 4,480 shapes four ways. The JSON report and two adjacent JSONL files
record the results and execution traces. The optional native check requires
the Rust builder for iteration, count and exists. After accessing qs.query,
iteration can lower the materialized Query back into the Rust builder or
use the Rust renderer for resolved queries.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import itertools
import json
import os
import secrets
import subprocess
import sys
import tempfile
from asyncio.events import _get_running_loop
from collections import Counter
from pathlib import Path

import django
from asgiref.sync import SyncToAsync, sync_to_async
from django.conf import settings
from django.db import connection, connections, models
from django.db.backends.postgresql import compiler
from django.db.backends.signals import connection_created
from django.db.backends.utils import CursorWrapper
from django.db.models import Count, F, Max, Q, Sum
from django.db.models.lookups import GreaterThan
from psycopg.conninfo import conninfo_to_dict

SHAPES = 4480
TERMINALS = ("all", "count", "exists")
METHODS = (*TERMINALS, "replay")


def shapes(Entry, Group):
    terms = (
        Q(pk__in=[1, 3, 6]),
        Q(number__gt=1),
        Q(number__isnull=True),
        Q(number__in=[None, 2, -3]),
        Q(active=False),
        Q(title__icontains="_%"),
        Q(parent__pk__in=[3, 1]),
        Q(parent__active=True),
        Q(parent__number__isnull=True),
        Q(parent__parent__number__lte=2),
        Q(parent__parent__pk__isnull=True),
        Q(children__active=False),
        Q(children__number__isnull=True),
        Q(tags__name="blue"),
        Q(tags__name__in=["red", "blue"]),
        Q(tags__pk__isnull=True),
        Q(parent__tags__name="red"),
        Q(children__tags__pk__isnull=True),
    )

    def combinations(q, a, b, how):
        if how == "and":
            return q.filter(a & b)
        if how == "or":
            return q.filter(a | b)
        if how == "nested":
            return q.filter((a | ~b) & (Q(active=False) | b))
        if how == "branch":
            return q.filter(a).filter(b)
        if how == "negative":
            return q.exclude(a | b)
        if how == "exclude":
            return q.filter(a).exclude(b)
        raise AssertionError(how)

    for i, j, how in itertools.product(
        range(len(terms)),
        range(len(terms)),
        ("and", "or", "nested", "branch", "negative", "exclude"),
    ):
        a, b = terms[i], terms[j]
        name = f"filter/{i}/{j}/{how}"

        def filtered(a=a, b=b, how=how):
            return combinations(Entry.objects.all(), a, b, how)

        yield (
            name + "/base",
            lambda filtered=filtered: filtered().values_list("id", "number"),
        )
        yield (
            name + "/related",
            lambda filtered=filtered: filtered().values_list("id", "parent__number", "tags__name"),
        )

    groups = ("active", "number", "parent__active", "tags__name", "parent__number")
    for i, key, j in itertools.product(range(len(terms)), groups, range(5)):
        t = terms[i]

        def grouped(t=t, key=key, j=j):
            q = Entry.objects.filter(t).values(key)
            if j == 0:
                return q.annotate(n=Count("id"), top=Max("number")).values_list(key, "n", "top")
            if j == 1:
                return q.annotate(n=Count("tags", distinct=True)).filter(n__gte=1).values_list(key, "n")
            if j == 2:
                return q.annotate(n=Sum("number", filter=Q(active=True))).values_list(key, "n")
            if j == 3:
                return q.annotate(n=Count("children", filter=Q(children__active=True))).values_list(key, "n")
            return q.annotate(n=Count("tags")).filter(Q(n__gt=1) | Q(number__isnull=True)).values_list(key, "n")

        yield f"group/{i}/{key}/{j}", grouped

    for i, term in enumerate(terms):

        def select(term=term):
            return Entry.objects.filter(term)

        yield (
            f"projection/{i}/joined_sum",
            lambda select=select: (
                select().annotate(total=F("parent__number") + F("number")).values_list("id", "total", "number")
            ),
        )
        yield (
            f"projection/{i}/alias",
            lambda select=select: (
                select().alias(v=F("number") * 2).filter(v__gte=1).annotate(n=F("v") - F("id")).values_list("n", "id")
            ),
        )
        yield (
            f"projection/{i}/comparison",
            lambda select=select: (
                select().annotate(ok=GreaterThan(F("number"), F("parent__number"))).values_list("id", "ok")
            ),
        )
        yield (
            f"projection/{i}/filtered",
            lambda select=select: (
                select().annotate(n=Count("tags", filter=Q(tags__name="red"))).filter(n__gt=0).values_list("n", "id")
            ),
        )
        yield (
            f"projection/{i}/reverse",
            lambda select=select: (
                select().annotate(n=Count("children")).filter(children__active=True).values_list("n", "id")
            ),
        )
        yield (
            f"projection/{i}/sliced",
            lambda select=select: (
                select().order_by("parent__number", "-number", "id", "tags__name").values_list("id", "tags__name")[1:5]
            ),
        )
        yield (
            f"projection/{i}/fallback",
            lambda select=select: select().values_list("id", "parent__number").distinct(),
        )

    for i, j in itertools.product(range(4), range(4)):
        yield (
            f"reverse/{i}/{j}",
            lambda i=i, j=j: (
                Group.objects.filter(entries__parent__number__gte=i)
                .filter(entries__number__lte=j)
                .values_list("id", "entries__id")
            ),
        )


def config(mode, server_binding):
    opts = conninfo_to_dict(os.environ["DJANGO_BOLT_TEST_POSTGRES_DSN"])
    db = {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": opts.pop("dbname", "postgres"),
        "USER": opts.pop("user", ""),
        "PASSWORD": opts.pop("password", ""),
        "HOST": opts.pop("host", ""),
        "PORT": opts.pop("port", ""),
        "OPTIONS": opts,
        "TEST": {"NAME": "bolt_composed_" + secrets.token_hex(8)},
    }
    if server_binding:
        opts.update(server_side_binding=True, prepare_threshold=1)
    apps = ["django.contrib.contenttypes", "django.contrib.auth"]
    if mode != "django":
        apps.append("django_bolt.orm")
    settings.configure(
        SECRET_KEY="parity",
        INSTALLED_APPS=apps,
        DATABASES={"default": db},
        USE_TZ=True,
        TIME_ZONE="UTC",
    )
    django.setup()


def exercise(mode, server_binding, dest, prefix):
    config(mode, server_binding)
    # Group requires the configured app registry.
    from django.contrib.auth.models import Group  # noqa: PLC0415

    class Entry(models.Model):
        title = models.CharField(max_length=30)
        number = models.IntegerField(null=True)
        active = models.BooleanField(null=True)
        parent = models.ForeignKey("self", null=True, on_delete=models.SET_NULL, related_name="children")
        tags = models.ManyToManyField(Group, related_name="entries")

        class Meta:
            app_label = "auth"

    output = {}
    trace = None
    if mode != "django":
        from django_bolt import _orm_native, _orm_resolved  # noqa: PLC0415

        if __package__:
            from .django_orm_parity import NativeSQL  # noqa: PLC0415
        else:
            from django_orm_parity import NativeSQL  # noqa: PLC0415

        trace = NativeSQL()
        select = _orm_native.compile_select.__code__
        resolved = _orm_resolved.compile_statement.__code__
        assert _orm_native.enabled
    calls = Counter()
    locations = {
        **{getattr(compiler, name).as_sql.__code__: "as_sql" for name in compiler.__all__},
        CursorWrapper.execute.__code__: "execute",
        SyncToAsync.thread_handler.__code__: "dispatch",
    }
    observed = Counter()
    caller = None

    def observe(code, offset):
        where = "loop" if _get_running_loop() is caller else "thread"
        observed[f"{locations[code]}_{where}"] += 1

    def compiled(code, offset, result):
        frame = sys._getframe(1).f_locals
        if origin := trace.record(code, result, frame):
            assert _get_running_loop() is caller
            observed[f"{trace.codes[code]}_{origin}_loop"] += 1
        elif result is not None and code in (select, resolved):
            assert _get_running_loop() is caller
            if code is resolved:
                observed["resolved_loop"] += 1
            else:
                calls[frame["terminal"]] += 1

    async def evaluate():
        nonlocal caller
        caller = asyncio.get_running_loop()
        try:
            # Keep the first connection and cold initialization outside the trace.
            assert (await Entry.objects.aget(pk=1)).pk == 1
            for name, build in shapes(Entry, Group):
                if prefix and not name.startswith(prefix):
                    continue
                assert name not in output
                values = []
                native = []
                traces = []
                for method in METHODS:
                    calls.clear()
                    observed.clear()
                    if trace is not None:
                        trace.reset()
                    try:
                        qs = build()
                        if method == "replay":
                            # Force the pending plan into Django before evaluating it.
                            _ = qs.query
                        if method == "count":
                            value = await qs.acount()
                        elif method == "exists":
                            value = await qs.aexists()
                        else:
                            value = [repr(row) async for row in qs]
                            if not name.endswith("/sliced"):
                                value.sort()
                        values.append(value)
                    except Exception as exc:
                        raise RuntimeError((mode, name, method)) from exc
                    native.append(dict(calls))
                    traces.append(dict(observed))
                output[name] = {"values": values, "native": native, "traces": traces}
        finally:
            await sync_to_async(connections.close_all)()

    opened = []

    def track(sender, connection, **kwargs):
        opened.append(connection)

    original = connection.settings_dict["NAME"]
    # Django 5.2 serializes all registered models at database creation
    # by default. Our fixture table gets created immediately afterwards.
    options = {"serialize": False} if django.VERSION < (6, 0) else {}
    connection.creation.create_test_db(verbosity=0, **options)
    connection_created.connect(track)
    try:
        with connection.schema_editor() as editor:
            if Entry._meta.db_table not in connection.introspection.table_names():
                editor.create_model(Entry)
        Group.objects.bulk_create([Group(pk=j, name=n) for j, n in enumerate(("red", "blue", "green", "unused"), 1)])
        rows = [
            (None, None, None, (1, 2)),
            (-3, True, None, (3,)),
            (2, False, 1, (1, 3)),
            (4, True, 1, ()),
            (2, True, 2, (1, 2, 3)),
            (None, False, 3, (2,)),
            (1, None, 3, (1,)),
            (-1, True, 6, ()),
        ]
        for pk, (number, active, parent, tags) in enumerate(rows, 1):
            obj = Entry.objects.create(
                pk=pk,
                title=f"row{pk}" + ("_%" if pk % 3 == 0 else ""),
                number=number,
                active=active,
                parent_id=parent,
            )
            obj.tags.add(*tags)
        connections.close_all()
        monitor = sys.monitoring
        tool = monitor.PROFILER_ID
        event = monitor.events.PY_RETURN
        monitor.use_tool_id(tool, "ORM execution trace")
        monitor.register_callback(tool, monitor.events.PY_START, observe)
        for code in locations:
            monitor.set_local_events(tool, code, monitor.events.PY_START)
        if trace is not None:
            monitor.register_callback(tool, event, compiled)
            for code in trace.codes:
                monitor.set_local_events(tool, code, event)
        try:
            asyncio.run(evaluate())
        finally:
            for code in locations:
                monitor.set_local_events(tool, code, 0)
            monitor.register_callback(tool, monitor.events.PY_START, None)
            if trace is not None:
                for code in trace.codes:
                    monitor.set_local_events(tool, code, 0)
                monitor.register_callback(tool, event, None)
            monitor.free_tool_id(tool)
        assert ("django_bolt" in sys.modules) == (mode != "django")
        dest.write_text(json.dumps({"django": django.get_version(), "data": output}))
    finally:
        connection_created.disconnect(track)
        for wrapper in opened:
            if wrapper.connection is not None:
                wrapper.inc_thread_sharing()
                try:
                    wrapper.close()
                finally:
                    wrapper.dec_thread_sharing()
        connection.creation.destroy_test_db(original, verbosity=0)


def digest(items):
    raw = json.dumps({k: v["values"] for k, v in items.items()}, sort_keys=True).encode()
    return hashlib.sha256(raw).hexdigest()


def details(src, mode):
    return src.with_name(src.stem + "-" + mode + ".jsonl")


def family(name):
    parts = name.split("/")
    if parts[0] == "filter":
        return f"filter/{parts[3]}"
    if parts[0] in ("group", "projection"):
        return f"{parts[0]}/{parts[-1]}"
    return parts[0]


def check_native(records, require_native):
    """Report coverage only after checking every result against stock Django."""
    failed = set()
    for index, terminal in enumerate(TERMINALS):
        missed = [name for name, case in records.items() if not case["native"][index]]
        total = len(records)
        print(f"{terminal}: {total - len(missed)}/{total} native, {len(missed)} fallbacks")
        if missed:
            failed.update(missed)
            print("  Fallbacks by family", dict(Counter(map(family, missed))))
            print("  First fallbacks", ", ".join(missed[:5]))
    print(f"All three terminals native for {len(records) - len(failed)}/{len(records)} shapes")
    if require_native and failed:
        raise SystemExit(f"Expected native compilation for all three terminals, missing {len(failed)} shapes")


def verify_file(src, require_native=False):
    data = json.loads(src.read_text())
    assert data["source_sha256"] == hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    assert data["queries"] > 0 and data["evaluations"] == len(METHODS) * data["queries"]
    if not data["prefix"]:
        assert data["queries"] == SHAPES
    assert data["control_sha256"] == data["candidate_sha256"]
    outcomes = {}
    for mode, key in (("django", "control"), ("app", "candidate")):
        records = {}
        for line in details(src, mode).read_text().splitlines():
            name, result = json.loads(line)
            assert name not in records
            assert len(result["values"]) == len(result["native"]) == len(result["traces"]) == 4
            assert result["values"][0] == result["values"][3], name
            for native, trace in zip(result["native"], result["traces"], strict=True):
                assert trace and all(isinstance(n, int) and n > 0 for n in trace.values())
                if mode == "django":
                    assert not native
                    assert trace.get("execute_thread") == 1, (name, trace)
                    assert trace.get("dispatch_thread") == 1, (name, trace)
                    assert trace.get("as_sql_thread", 0) >= 1, (name, trace)
                    assert not any(k.endswith("_loop") for k in trace), (name, trace)
                else:
                    # Check placement for Django-compiled queries and replay too.
                    # A SELECT template hit can avoid a second as_sql() call.
                    assert trace.get("execute_loop") == 1, (name, trace)
                    assert not any(k.endswith("_thread") for k in trace), (name, trace)
                    if native:
                        assert "as_sql_loop" not in trace, (name, trace)
            records[name] = result
        assert len(records) == data["queries"]
        assert digest(records) == data[key + "_sha256"]
        outcomes[mode] = records
    assert outcomes["django"].keys() == outcomes["app"].keys()
    counts = Counter()
    totals = {mode: {method: Counter() for method in METHODS} for mode in outcomes}
    for name, result in outcomes["app"].items():
        control = outcomes["django"][name]
        assert control["values"] == result["values"]
        for i, method in enumerate(METHODS):
            native = result["native"][i]
            # Replay evaluates the materialized QuerySet by iteration. If it
            # lowers back into the builder its terminal is still "all".
            terminal = "all" if method == "replay" else method
            assert not native or native == {terminal: 1}, (name, method, native)
            counts.update(native)
            for mode in outcomes:
                totals[mode][method].update(outcomes[mode][name]["traces"][i])
            if require_native:
                # Require one successful compilation and a matching trip
                # through the driver. A cached template alone isn't enough.
                trace = result["traces"][i]
                assert native or method == "replay", (name, method, trace)
                assert "as_sql_loop" not in trace, (name, method, trace)
                assert trace.get("resolved_loop", 0) == int(not native), (name, method, trace)
                source = "compiled" if native else "resolved"
                driver = {key: n for key, n in trace.items() if key.startswith(("submit_", "complete_"))}
                assert driver == {f"submit_{source}_loop": 1, f"complete_{source}_loop": 1}, (name, method, trace)
    assert dict(counts) == data["native"]
    print("Calls by terminal", json.dumps(totals, sort_keys=True))
    check_native(outcomes["app"], require_native)
    direct = sum(bool(case["native"][3]) for case in outcomes["app"].values())
    resolved = totals["app"]["replay"]["resolved_loop"]
    print(
        f"Rust replayed {direct + resolved}/{len(outcomes['app'])} materialized queries ({direct} direct, {resolved} resolved)"
    )
    assert all(counts[terminal] > 0 for terminal in TERMINALS), counts
    return data


def main():
    if not __debug__:
        raise SystemExit("Run with Python assertions enabled")
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("output", type=Path, help="JSON summary path, with per-shape JSONL files alongside")
    p.add_argument("--mode", choices=("django", "app"), help=argparse.SUPPRESS)
    p.add_argument("--server-binding", action="store_true", help="Use server-side binding and prepare_threshold=1")
    p.add_argument("--prefix", default="", help="Debug a subset of shape names, e.g. filter/0/11/")
    p.add_argument(
        "--require-native", action="store_true", help="Require native compilation for every terminal, including replay"
    )
    p.add_argument("--verify", action="store_true", help="Recheck the recorded files without PostgreSQL")
    args = p.parse_args()
    if args.verify:
        if args.mode or args.server_binding or args.prefix:
            p.error("--verify uses the binding and prefix in the saved report")
        verify_file(args.output, args.require_native)
        return
    if not os.environ.get("DJANGO_BOLT_TEST_POSTGRES_DSN"):
        p.error("Set DJANGO_BOLT_TEST_POSTGRES_DSN to a local PostgreSQL instance with CREATEDB permission")
    if args.mode:
        exercise(args.mode, args.server_binding, args.output, args.prefix)
        return

    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        results = {}
        for mode in ("django", "app"):
            dest = root / mode
            cmd = [
                sys.executable,
                __file__,
                str(dest),
                "--mode",
                mode,
                "--prefix",
                args.prefix,
            ]
            if args.server_binding:
                cmd.append("--server-binding")
            subprocess.run(cmd, check=True)
            result = json.loads(dest.read_text())
            print(mode, result["django"], len(result["data"]), flush=True)
            results[mode] = result
        assert results["app"]["django"] == results["django"]["django"]
        a, b = [results[m]["data"] for m in ("django", "app")]
        assert a and a.keys() == b.keys()
        misses = []
        counts = Counter()
        for k in a:
            if a[k]["values"] != b[k]["values"]:
                misses.append(k)
                if len(misses) <= 5:
                    print(k, "plain", str(a[k])[:470], "candidate", str(b[k])[:470])
            assert all(not v for v in a[k]["native"])
            for d in b[k]["native"]:
                counts.update(d)
        print(f"Result mismatches: {len(misses)}/{len(a)} shapes", misses[:35])
        if misses:
            print("  Mismatches by family", dict(Counter(map(family, misses))))
            for i, method in enumerate(METHODS):
                count = sum(a[k]["values"][i] != b[k]["values"][i] for k in misses)
                print(f"  {method}: {count} mismatches")
        assert not misses
        assert all(v["values"][0] == v["values"][3] for v in a.values())
        meta = {
            "django": results["app"]["django"],
            "source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            "server_binding": args.server_binding,
            "prefix": args.prefix,
            "queries": len(a),
            "evaluations": len(a) * len(METHODS),
            "native": dict(counts),
            "control_sha256": digest(a),
            "candidate_sha256": digest(b),
        }
        print(meta)
        for mode, result in results.items():
            with details(args.output, mode).open("w") as fh:
                for name, row in result["data"].items():
                    print(json.dumps([name, row], separators=(",", ":")), file=fh)
        args.output.write_text(json.dumps(meta, indent=2) + "\n")
        verify_file(args.output, args.require_native)


if __name__ == "__main__":
    main()
