"""Measure warm ORM calls inside one Bolt worker or a regular Django app.

Set DJANGO_BOLT_TEST_POSTGRES_DSN to a test server with CREATEDB access, then
run "uv run --no-sync python python/benchmark/async_orm.py" with a built wheel.
Run the same file against both revisions on an otherwise idle machine. The
default output is median microseconds per operation, excluding HTTP and
fixture setup. With --concurrency greater than one, output is aggregate
operations per second across that many tasks on the same worker.
Add --prefetch to run the relation workloads in isolation.
Add --scalars to measure count, existence and membership queries.
Use --combined to exercise construction, hydration, joins and aggregates.
Use --writes to compare single-statement updates and bulk inserts.
Use --mutations to compare asave(), acreate() and eight-row abulk_update().
Use --lifecycle to measure get-or-create, updates, deletes, split batches
and transactional row locking with the same committed state checks.
Use --extended --iterations 16 for conflicts, mixed keys, cascading deletes,
eight-row writes and transactional iterators over 4,096 keys in chunks of 128.
Use --churn --iterations 384 to cycle through 192 IN-list lengths and
mix in eight hot lengths. Each query checks its expected result.
Use --interception to compare native async calls, bound methods, list()
and a synchronous helper that issues two queries. Use --trace-dispatch
instead to trace one warm call per workload without timing it.
The trace counts asgiref handoffs (to_thread and to_loop). It reports
where Django builds statements (as_sql), compiles nodes and executes SQL.
Add --full-compiler to --churn, --interception or --trace-dispatch to
measure the same loop queries with Django compiling each SELECT.
Add --django to compare with Django's normal async ORM on the same worker.
Use --standalone to exercise app registration with asyncio.run(), without a
Bolt server. Use --standalone --django to disable loop queries on that loop.
"""

import argparse
import asyncio
import json
import math
import os
import secrets
import statistics
import sys
import time

import django
from asgiref.sync import AsyncToSync, SyncToAsync, sync_to_async
from django.conf import settings
from django.db import connection, connections
from django.db.backends.signals import connection_created
from django.db.backends.utils import CursorWrapper
from django.db.models import F
from django.db.models.sql.compiler import SQLCompiler, SQLUpdateCompiler
from psycopg.conninfo import conninfo_to_dict, make_conninfo

urlpatterns = []
ROWS = 128
ITERATIONS = 150
STREAM_ROWS = 4096
STREAM_CHUNK = 128


def relation_checks(collect):
    from django.contrib.auth.models import Group, Permission  # noqa: PLC0415
    from django.contrib.contenttypes.models import ContentType  # noqa: PLC0415
    from django.db.models import Prefetch  # noqa: PLC0415

    types = ContentType.objects.filter(app_label="bench").order_by("id")
    groups = Group.objects.order_by("id")[:4]
    first = Prefetch("permission_set", queryset=Permission.objects.order_by("id")[:1], to_attr="first_permission")
    return {
        "reverse_fk": lambda _: collect(types.prefetch_related("permission_set")),
        "reverse_sliced": lambda _: collect(types.prefetch_related(first)),
        "reverse_then_m2m": lambda _: collect(types.prefetch_related("permission_set__group_set")),
        "m2m_then_fk": lambda _: collect(groups.prefetch_related("permissions__content_type")),
        "shared_parent": lambda _: collect(
            types.prefetch_related("permission_set__group_set", "permission_set__content_type")
        ),
        "direct_m2m": lambda _: collect(groups.prefetch_related("permissions")),
    }


def scalar_checks(qs, obj):
    from django.contrib.auth.models import Permission  # noqa: PLC0415

    permissions = Permission.objects.order_by("id")
    return {
        "count": lambda _: qs.acount(),
        "exists": lambda _: qs.aexists(),
        "contains": lambda _: qs.acontains(obj),
        "filtered_count": lambda i: qs.filter(pk__gte=i % ROWS + 1).acount(),
        "filtered_exists": lambda i: qs.filter(name=f"group {i}").aexists(),
        "foreign_key_model": lambda i: permissions.filter(codename=f"view_{i % 3}").afirst(),
        # More shapes than the cache holds, plus two cases that cannot use it.
        "varying_in": lambda i: qs.filter(pk__in=range(1, i + 2)).aexists(),
        "sliced_count": lambda i: qs[i % 32 : i % 32 + 8].acount(),
        "joined_exists": lambda i: permissions.filter(content_type__model=f"model_{i % 4}").aexists(),
    }


def combined_checks(qs, collect):
    from django.contrib.auth.models import Permission  # noqa: PLC0415
    from django.db.models import Count, Max, Min  # noqa: PLC0415

    permissions = Permission.objects.order_by("id")
    return {
        "get": lambda i: qs.aget(pk=i % ROWS + 1),
        "unordered_first": lambda _: qs.model.objects.afirst(),
        "latest": lambda _: qs.alatest("id"),
        "models_128": lambda _: collect(qs.all()),
        "values_128": lambda _: collect(qs.values("id", "name")),
        "select_related": lambda i: (
            permissions.select_related("content_type").filter(codename=f"view_{i % 3}").afirst()
        ),
        "joined_filter": lambda i: permissions.filter(content_type__model=f"model_{i % 4}").aexists(),
        "summary": lambda i: qs.filter(pk__gte=i % ROWS + 1).aaggregate(n=Count("id"), lo=Min("id"), hi=Max("id")),
        "annotation": lambda i: qs.filter(pk__gte=i % ROWS + 1).annotate(n=Count("id")).afirst(),
        "bulk_projection": lambda i: qs.values("name").ain_bulk([i % ROWS + 1]),
        "changing_in": lambda i: qs.filter(pk__in=range(1, i + 2)).aexists(),
    }


def write_checks(qs):
    from itertools import count  # noqa: PLC0415

    sequence = count()

    async def update(i):
        changed = await qs.filter(pk=i % ROWS + 1).aupdate(name=F("name"))
        if changed != 1:
            raise RuntimeError("Wrong UPDATE count")

    async def insert(_):
        batch = [qs.model(name=f"new-{next(sequence)}") for _ in range(8)]
        rows = await qs.abulk_create(batch)
        if len(rows) != 8 or any(row.pk is None for row in rows):
            raise RuntimeError("Missing INSERT result")

    return {"update": update, "insert_8": insert}


def interception_checks(qs):
    def lookup(get):
        async def run(i):
            pk = i % ROWS + 1
            row = await get(pk=pk)
            if row.pk != pk or row.name != f"group {pk - 1}":
                raise RuntimeError("Wrong group")

        return run

    async def count(i):
        pk = i % ROWS + 1
        if await sync_to_async(qs.filter(pk__gte=pk).count)() != ROWS - pk + 1:
            raise RuntimeError("Wrong count")

    as_list = sync_to_async(list)

    async def project(i):
        pk = i % (ROWS - 7) + 1
        keys = qs.filter(pk__gte=pk).values_list("pk", flat=True)[:8]
        if await as_list(keys) != list(range(pk, pk + 8)):
            raise RuntimeError("Wrong projected keys")

    @sync_to_async
    def summary(pk):
        groups = qs.filter(pk__gte=pk)
        return groups.count(), list(groups.values_list("pk", flat=True)[:8])

    async def helper(i):
        pk = i % (ROWS - 7) + 1
        if await summary(pk) != (ROWS - pk + 1, list(range(pk, pk + 8))):
            raise RuntimeError("Wrong summary")

    async def update(i):
        group = qs.filter(pk=i % ROWS + 1)
        if await sync_to_async(group.update)(name=F("name")) != 1:
            raise RuntimeError("Wrong UPDATE count")

    return {
        "aget": lookup(qs.aget),
        "bound_get": lookup(sync_to_async(qs.get)),
        "manager_get": lookup(sync_to_async(qs.model.objects.get)),
        "bound_count": count,
        "list_8": project,
        "helper_2_reads": helper,
        "aupdate": write_checks(qs)["update"],
        "bound_update": update,
    }


async def trace_dispatch(checks):
    """Count asgiref dispatches, SQL generation, expression nodes and cursor calls.

    Template hits can skip as_sql(). The compile() count includes each
    predicate node that Django still compiles. Observe code objects so
    neither the compiler nor its callers see different method identities.
    """
    caller = asyncio.get_running_loop()
    dispatch = {SyncToAsync.thread_handler.__code__: "to_thread", AsyncToSync.__call__.__code__: "to_loop"}
    locations = {
        SQLCompiler.as_sql.__code__: "as_sql",
        SQLUpdateCompiler.as_sql.__code__: "as_sql",
        SQLCompiler.compile.__code__: "nodes",
        CursorWrapper.execute.__code__: "execute",
    }

    def record(code, _offset):
        if code in dispatch:
            counts[dispatch[code]] += 1
        else:
            where = "loop" if asyncio._get_running_loop() is caller else "thread"
            counts[f"{locations[code]}_{where}"] += 1

    for run in checks.values():
        await run(0)
    results = {}
    monitoring = sys.monitoring
    tool = monitoring.PROFILER_ID
    event = monitoring.events.PY_START
    monitoring.use_tool_id(tool, "ORM dispatch")
    try:
        monitoring.register_callback(tool, event, record)
        for code in (*dispatch, *locations):
            monitoring.set_local_events(tool, code, event)
        for name, run in checks.items():
            counts = {"to_thread": 0, "to_loop": 0}
            counts.update({f"{kind}_{where}": 0 for kind in locations.values() for where in ("loop", "thread")})
            await run(1)
            results[name] = counts
    finally:
        for code in (*dispatch, *locations):
            monitoring.set_local_events(tool, code, 0)
        monitoring.register_callback(tool, event, None)
        monitoring.free_tool_id(tool)
    return results


async def mutation_checks(qs, concurrency):
    from itertools import count  # noqa: PLC0415

    # Each task owns a row for asave and eight others for abulk_update.
    # Reuse loaded model instances and exclude the initial read from timings.
    rows = [row async for row in qs.all()]
    singles = rows[:concurrency]
    batches = [rows[i : i + 8] for i in range(concurrency, len(rows), 8)]
    sequence = count()
    inserted = {}

    def record(row):
        if row.pk is None or row._state.adding or row._state.db != "default":
            raise RuntimeError("Missing saved model state")
        inserted[row.pk] = row.name

    async def save_insert(_):
        row = qs.model(name=f"insert-{next(sequence)}")
        await row.asave()
        record(row)

    async def create(_):
        record(await qs.acreate(name=f"create-{next(sequence)}"))

    async def save_update(i):
        row = singles[i % concurrency]
        row.name = f"update-{next(sequence)}"
        await row.asave(update_fields=["name"])

    async def bulk_update(i):
        batch = batches[i % concurrency]
        for row in batch:
            row.name = f"bulk-{next(sequence)}"
        if await qs.abulk_update(batch, ["name"]) != 8:
            raise RuntimeError("Wrong bulk update count")

    async def verify():
        expected = {row.pk: row.name for row in rows}
        expected.update(inserted)
        actual = {pk: name async for pk, name in qs.values_list("pk", "name")}
        if actual != expected:
            raise RuntimeError("Persisted rows differ from mutation results")

    return {
        "asave_insert": save_insert,
        "asave_update": save_update,
        "acreate": create,
        "abulk_update_8": bulk_update,
    }, verify


def lifecycle_checks(iterations, concurrency, use_loop):
    """Run the same data changes with this revision's supported execution paths."""
    from itertools import count  # noqa: PLC0415

    from django.db import models, transaction  # noqa: PLC0415

    from django_bolt import async_orm  # noqa: PLC0415

    class Entry(models.Model):
        name = models.CharField(max_length=100, unique=True)
        value = models.IntegerField(default=0)

        class Meta:
            app_label = "bench"

    with connection.schema_editor() as editor:
        editor.create_model(Entry)
    items = Entry.objects
    targets = items.bulk_create([Entry(name=f"target-{i}") for i in range(concurrency)])
    batches = items.bulk_create([Entry(name=f"change-{i}") for i in range(concurrency * 8)])
    deletions = iter(items.bulk_create([Entry(name=f"remove-{i}") for i in range(iterations * 6)]))
    sequence = count(1)
    completed = 0

    async def existing(i):
        target = targets[i % concurrency]
        row, created = await items.aget_or_create(name=target.name)
        if created or row.pk != target.pk:
            raise RuntimeError("Wrong existing row")

    async def missing(_):
        name = f"added-{next(sequence)}"
        row, created = await items.aget_or_create(name=name)
        if not created or not row.pk or row.name != name:
            raise RuntimeError("Wrong created row")

    async def update(i):
        target = targets[i % concurrency]
        value = next(sequence)
        row, created = await items.aupdate_or_create(name=target.name, defaults={"value": value})
        if created or row.pk != target.pk or row.value != value:
            raise RuntimeError("Wrong updated row")
        target.value = value

    async def delete(_):
        key = next(deletions).pk
        if await items.filter(pk=key).adelete() != (1, {Entry._meta.label: 1}):
            raise RuntimeError("Wrong delete count")

    async def create_batches(_):
        rows = [Entry(name=f"insert-{next(sequence)}") for _ in range(8)]
        await items.abulk_create(rows, batch_size=4)
        if any(row.pk is None for row in rows):
            raise RuntimeError("Missing primary key")

    async def update_batches(i):
        start = (i % concurrency) * 8
        rows = batches[start : start + 8]
        for row in rows:
            row.value = next(sequence)
        if await items.abulk_update(rows, ["value"], batch_size=4) != 8:
            raise RuntimeError("Wrong batch update count")

    @sync_to_async
    def change_on_thread(pk):
        with transaction.atomic():
            row = items.select_for_update().get(pk=pk)
            row.value += 1
            row.save(update_fields=["value"])

    async def change(i):
        target = targets[i % concurrency]
        if use_loop and hasattr(async_orm, "atomic"):
            async with async_orm.atomic():
                row = await items.select_for_update().aget(pk=target.pk)
                row.value += 1
                await row.asave(update_fields=["value"])
        else:
            await change_on_thread(target.pk)
        target.value += 1

    async def verify():
        nonlocal completed
        completed += iterations
        expected = {r.pk: r.value for r in targets + batches}
        actual = {pk: value async for pk, value in items.filter(pk__in=expected).values_list("pk", "value")}
        if actual != expected:
            raise RuntimeError("Unexpected committed values")
        for prefix, n in (("added-", completed), ("insert-", completed * 8), ("remove-", 6 * iterations - completed)):
            if await items.filter(name__startswith=prefix).acount() != n:
                raise RuntimeError(f"Unexpected row count for {prefix}")

    return {
        "get_or_create_hit": existing,
        "get_or_create_miss": missing,
        "update_or_create_hit": update,
        "delete": delete,
        "create_2x4": create_batches,
        "update_2x4": update_batches,
        "locked_change": change,
    }, verify


def extended_checks(iterations, concurrency, use_loop, chunk_size):
    from contextlib import aclosing, closing  # noqa: PLC0415
    from functools import partial  # noqa: PLC0415
    from itertools import count  # noqa: PLC0415

    from django.contrib.auth.models import Group  # noqa: PLC0415
    from django.db import models, transaction  # noqa: PLC0415

    from django_bolt import async_orm  # noqa: PLC0415

    # Use an installed app so Django's deletion collector sees the reverse FK.
    class BenchEntry(models.Model):
        name = models.CharField(max_length=100, unique=True)
        value = models.IntegerField(default=0)

        class Meta:
            app_label = "auth"

    class BenchChild(models.Model):
        parent = models.ForeignKey(BenchEntry, on_delete=models.CASCADE)

        class Meta:
            app_label = "auth"

    with connection.schema_editor() as editor:
        editor.create_model(BenchEntry)
        editor.create_model(BenchChild)
    items = BenchEntry.objects
    # Give each task disjoint targets for upserts and both update workloads.
    targets = items.bulk_create([BenchEntry(name=f"target-{i}") for i in range(concurrency * 24)])
    batches = [targets[i : i + 8] for i in range(0, len(targets), 8)]
    parents = items.bulk_create([BenchEntry(name=f"remove-{i}") for i in range(iterations * 6)])
    BenchChild.objects.bulk_create([BenchChild(parent_id=row.pk) for row in parents for _ in range(2)])
    deletions = iter(parents)
    sequence = count(1)
    completed = 0

    async def ignore(i):
        rows = [BenchEntry(name=row.name) for row in batches[i % concurrency]]
        await items.abulk_create(rows, ignore_conflicts=True)
        if any(row.pk is not None or not row._state.adding for row in rows):
            raise RuntimeError("Unexpected keys for ignored conflicts")

    async def upsert(i):
        group = batches[i % concurrency]
        rows = [BenchEntry(name=row.name, value=next(sequence)) for row in group]
        await items.abulk_create(rows, update_conflicts=True, unique_fields=["name"], update_fields=["value"])
        for row, target in zip(rows, group, strict=True):
            if row.pk != target.pk:
                raise RuntimeError("Wrong key returned for upsert")
            target.value = row.value

    async def insert(_, mixed):
        # Negative explicit keys cannot collide with PostgreSQL's sequence.
        start = next(sequence)
        rows = [BenchEntry(pk=-(start * 8 + j) if mixed and j % 2 else None, name=f"add-{start}-{j}") for j in range(8)]
        await items.abulk_create(rows, batch_size=None if mixed else 1)
        if any(not row.pk or (row.pk < 0) != bool(mixed and j % 2) for j, row in enumerate(rows)):
            raise RuntimeError("Wrong primary keys after bulk insert")

    async def update(i, size):
        offset = concurrency if size == 8 else 2 * concurrency
        rows = batches[offset + i % concurrency]
        for row in rows:
            row.value = next(sequence)
        if await items.abulk_update(rows, ["value"], batch_size=size) != 8:
            raise RuntimeError("Wrong count for bulk update")

    async def cascade(_):
        result = await items.filter(pk=next(deletions).pk).adelete()
        if result != (3, {BenchEntry._meta.label: 1, BenchChild._meta.label: 2}):
            raise RuntimeError("Wrong cascade counts")

    keys = Group.objects.order_by("pk").values_list("pk", flat=True)

    @sync_to_async
    def read_on_thread(limit):
        with transaction.atomic(), closing(keys.iterator(chunk_size=chunk_size)) as stream:
            seen = 0
            for key in stream:
                seen += 1
                if key != seen:
                    raise RuntimeError("Wrong key in transactional iterator")
                if seen == limit:
                    break
            return seen

    async def read(_, limit):
        # Include explicit early close and COMMIT in the first-row and chunk timings.
        if use_loop:
            async with async_orm.atomic(), aclosing(keys.aiterator(chunk_size=chunk_size)) as stream:
                seen = 0
                async for key in stream:
                    seen += 1
                    if key != seen:
                        raise RuntimeError("Wrong key in transactional iterator")
                    if seen == limit:
                        break
        else:
            seen = await read_on_thread(limit)
        if seen != (limit or STREAM_ROWS):
            raise RuntimeError("Wrong row count in transactional iterator")

    async def verify():
        nonlocal completed
        completed += iterations
        expected = {r.pk: r.value for r in targets}
        actual = {pk: value async for pk, value in items.filter(pk__in=expected).values_list("pk", "value")}
        if actual != expected or await items.filter(name__startswith="add-").acount() != 16 * completed:
            raise RuntimeError("Unexpected committed write results")
        if await BenchChild.objects.acount() != 2 * (len(parents) - completed):
            raise RuntimeError("Unexpected child count after deletion")

    return {
        "ignore_8": ignore,
        "upsert_8": upsert,
        "mixed_8": partial(insert, mixed=True),
        "cascade_1x2": cascade,
        "update_1x8": partial(update, size=8),
        "update_8x1": partial(update, size=1),
        "create_8x1": partial(insert, mixed=False),
        "atomic_first_4096": partial(read, limit=1),
        "atomic_chunk_4096": partial(read, limit=chunk_size),
        "atomic_full_4096": partial(read, limit=None),
    }, verify


def churn_checks(qs):
    from itertools import count  # noqa: PLC0415

    def workload(hot, cold):
        # Continue the sequence across batches, even with several tasks.
        sequence = count()

        async def run(_):
            i = next(sequence)
            index = i // 2 if hot and cold else i
            frequent = hot and (not cold or i % 2 == 0)
            length = index % 8 + 1 if frequent else index % 192 + 9
            # Alternate the result for every shape to catch stale parameters.
            expected = (index // (8 if frequent else 192)) % 2 == 0
            start = 1 if expected else ROWS + 1
            found = await qs.filter(pk__in=range(start, start + length)).aexists()
            if found != expected:
                raise RuntimeError("Wrong IN-list result")

        return run

    return {
        "in_hot": workload(hot=True, cold=False),
        "in_churn": workload(hot=False, cold=True),
        "in_mixed": workload(hot=True, cold=True),
    }


def seed_relations():
    from django.contrib.auth.models import Group, Permission  # noqa: PLC0415
    from django.contrib.contenttypes.models import ContentType  # noqa: PLC0415

    for n in range(4):
        content = ContentType.objects.create(app_label="bench", model=f"model_{n}")
        permissions = Permission.objects.bulk_create(
            [Permission(content_type=content, codename=f"view_{i}", name=f"view {i}") for i in range(3)]
        )
        Group.objects.get(pk=n + 1).permissions.add(*permissions)


def measure(args):
    concurrency, iterations = args.concurrency, args.iterations
    from django.contrib.auth.models import Group  # noqa: PLC0415 - Django needs configured settings

    from django_bolt import async_orm  # noqa: PLC0415

    seed_count = concurrency * 9 if args.mutations else ROWS
    if args.extended:
        seed_count = STREAM_ROWS
    Group.objects.bulk_create([Group(name=f"group {n}") for n in range(seed_count)])
    if args.prefetch or args.scalars or args.combined:
        seed_relations()
    if args.lifecycle:
        lifecycle = lifecycle_checks(iterations, concurrency, not args.django)
    if args.extended:
        extended = extended_checks(iterations, concurrency, not args.django, args.stream_chunk)

    async def bench() -> dict:
        if async_orm.enabled != settings.BOLT_ASYNC_ORM_ON_LOOP:
            raise RuntimeError("This worker does not support the requested async ORM mode.")
        qs = Group.objects.order_by("id")
        obj = await qs.aget(pk=1)
        cached = qs[:10]

        async def collect(queryset):
            return [row async for row in queryset]

        await collect(cached)
        checks = {
            "cached_first": lambda _: cached.afirst(),
            "prefetch_exists": lambda _: qs.prefetch_related("permissions").aexists(),
            "aget": lambda i: qs.aget(pk=i % ROWS + 1),
            "aexists": lambda _: qs.aexists(),
            "afirst": lambda _: qs.afirst(),
            "cached_iteration": lambda _: collect(cached),
            "acontains": lambda _: qs.acontains(obj),
            "aearliest": lambda _: qs.aearliest("id"),
            "alatest": lambda _: qs.alatest("id"),
            "ain_bulk": lambda _: qs.ain_bulk([1, 2, 3]),
            "flat": lambda _: collect(qs.values_list("id", flat=True)),
            "values": lambda _: collect(qs.values("id", "name")),
            "scalar": lambda i: async_orm.fetch("default", "SELECT %s::int", (i,)),
            "mixed_512": lambda _: async_orm.fetch(
                "default",
                "SELECT x, x::bigint, x::text, x % 2 = 0, x::float8 FROM generate_series(1, 512) AS x",
                None,
            ),
            # More shapes than a single connection's statement cache can hold.
            "varying_in": lambda i: qs.filter(pk__in=range(1, i + 2)).aexists(),
        }

        if args.prefetch:
            checks = relation_checks(collect)
        elif args.scalars:
            checks = scalar_checks(qs, obj)
        elif args.combined:
            checks = combined_checks(qs, collect)
            if django.VERSION < (6, 1):
                del checks["bulk_projection"]
        elif args.writes:
            checks = write_checks(qs)
        elif args.mutations:
            checks, verify = await mutation_checks(qs, concurrency)
        elif args.lifecycle:
            checks, verify = lifecycle
        elif args.extended:
            checks, verify = extended
        elif args.churn:
            checks = churn_checks(qs)
        elif args.interception or args.trace_dispatch:
            checks = interception_checks(qs)
        elif not async_orm.enabled:
            # Raw loop driver calls have no Django ORM equivalent.
            del checks["scalar"], checks["mixed_512"]

        async def worker(run, offset):
            for i in range(offset, iterations, concurrency):
                await run(i)

        samples = {name: [] for name in checks}
        try:
            if args.trace_dispatch:
                return await trace_dispatch(checks)
            for batch in range(6):
                for name, run in checks.items():
                    start = time.perf_counter_ns()
                    if concurrency == 1:
                        await worker(run, 0)
                    else:
                        await asyncio.gather(*(worker(run, offset) for offset in range(concurrency)))
                    elapsed = time.perf_counter_ns() - start
                    if batch:  # Discard the first batch of every operation.
                        rate = iterations * 1e9 / elapsed
                        samples[name].append(elapsed / iterations / 1000 if concurrency == 1 else rate)
                if args.mutations or args.lifecycle or args.extended:
                    await verify()
        finally:
            await sync_to_async(connections.close_all)()
        return {name: round(statistics.median(times), 1) for name, times in samples.items()}

    if args.standalone:
        print(json.dumps(asyncio.run(bench())))
        return

    from django_bolt import BoltAPI  # noqa: PLC0415
    from django_bolt.testing import TestClient  # noqa: PLC0415

    api = BoltAPI()
    api.get("/bench")(bench)
    with TestClient(api, share_db_connection=False) as client:
        response = client.get("/bench")
        response.raise_for_status()
        print(response.text)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--django", action="store_true", help="Disable Bolt's on-loop ORM for comparison")
    parser.add_argument("--standalone", action="store_true", help="Use django_bolt.orm on a standard asyncio loop")
    workloads = parser.add_mutually_exclusive_group()
    workloads.add_argument("--prefetch", action="store_true", help="Measure relation prefetches")
    workloads.add_argument("--scalars", action="store_true", help="Measure count, existence and membership queries")
    workloads.add_argument("--combined", action="store_true", help="Measure joined reads, row building and aggregates")
    workloads.add_argument("--writes", action="store_true", help="Measure updates and eight-row inserts")
    workloads.add_argument("--mutations", action="store_true", help="Measure model saves, creates and bulk updates")
    workloads.add_argument(
        "--lifecycle", action="store_true", help="Measure upserts, deletes, batches and atomic changes"
    )
    workloads.add_argument("--extended", action="store_true", help="Measure bulk writes, cascades and atomic iterators")
    workloads.add_argument("--churn", action="store_true", help="Measure hot, changing and mixed IN-list queries")
    workloads.add_argument("--interception", action="store_true", help="Measure async calls and sync_to_async helpers")
    workloads.add_argument(
        "--trace-dispatch", action="store_true", help="Trace one warm call per interception workload"
    )
    parser.add_argument("--full-compiler", action="store_true", help="Disable SELECT template reuse")
    parser.add_argument("--server-binding", action="store_true")
    parser.add_argument("--prepare-threshold", type=int)
    parser.add_argument("--concurrency", type=int, default=1, help="Tasks per worker. Above 1, report ops/s.")
    parser.add_argument("--iterations", type=int, default=ITERATIONS, help="Operations per batch")
    parser.add_argument(
        "--db-delay-ms", type=float, default=0, help="Emulated PostgreSQL round-trip delay on localhost"
    )
    parser.add_argument("--stream-chunk", type=int, default=STREAM_CHUNK, help="Chunk size for --extended")
    args = parser.parse_args()
    if args.full_compiler and (args.django or not (args.churn or args.interception or args.trace_dispatch)):
        parser.error("--full-compiler requires --churn, --interception or --trace-dispatch with the Bolt ORM enabled")
    if not 1 <= args.concurrency <= args.iterations:
        parser.error(f"--concurrency must be between 1 and {args.iterations}")
    if args.prepare_threshold is not None and not args.server_binding:
        parser.error("--prepare-threshold requires --server-binding")
    if not 1 <= args.stream_chunk <= STREAM_ROWS:
        parser.error(f"--stream-chunk must be between 1 and {STREAM_ROWS}")
    if not math.isfinite(args.db_delay_ms) or args.db_delay_ms < 0:
        parser.error("Use a non-negative, finite --db-delay-ms")
    dsn = os.environ["DJANGO_BOLT_TEST_POSTGRES_DSN"]
    params = conninfo_to_dict(dsn)
    if not args.db_delay_ms:
        run(args, params)
        return
    from async_orm_http import HOST, database_link  # noqa: PLC0415

    if params.get("host") != HOST or params.get("hostaddr", HOST) != HOST:
        parser.error("The latency proxy requires a local DSN with host=127.0.0.1")
    port = params.get("port", "5432")
    if not port.isdecimal() or not 1 <= int(port) <= 65535:
        parser.error("Use a single PostgreSQL port")
    with database_link(make_conninfo(dsn, port=port), args.db_delay_ms) as proxied:
        run(args, conninfo_to_dict(proxied))


def run(args, params):
    params = params.copy()
    apps = ["django.contrib.contenttypes", "django.contrib.auth"]
    if args.standalone:
        apps.append("django_bolt.orm")
    settings.configure(
        SECRET_KEY="benchmark",
        INSTALLED_APPS=apps,
        ROOT_URLCONF=__name__,
        BOLT_ASYNC_ORM_ON_LOOP=not args.django,
        BOLT_ASYNC_ORM_WRITES_ON_LOOP=(
            args.writes or args.mutations or args.lifecycle or args.extended or args.interception or args.trace_dispatch
        )
        and not args.django,
        DATABASES={
            "default": {
                "ENGINE": "django.db.backends.postgresql",
                "NAME": params.pop("dbname", "postgres"),
                "USER": params.pop("user", ""),
                "PASSWORD": params.pop("password", ""),
                "HOST": params.pop("host", ""),
                "PORT": params.pop("port", ""),
                "OPTIONS": {
                    **params,
                    "server_side_binding": args.server_binding,
                    "prepare_threshold": args.prepare_threshold,
                },
                "TEST": {"NAME": f"bolt_bench_{secrets.token_hex(8)}"},
            }
        },
    )
    django.setup()
    original_name = connection.settings_dict["NAME"]
    connection.creation.create_test_db(verbosity=0)
    # A revision under test may fall back to several ORM pool threads.
    # Retain their wrappers so every session closes before the test DB drops.
    opened = []

    def track(sender, connection, **kwargs):
        opened.append(connection)

    connection_created.connect(track)
    try:
        if args.full_compiler:
            from unittest.mock import patch  # noqa: PLC0415

            from django_bolt import _orm_compiler, async_orm  # noqa: PLC0415

            if args.interception or args.trace_dispatch:
                # Evict every template on insertion. Keep the same driver,
                # expression checks and compiler methods for the trace.
                with patch.object(_orm_compiler, "_LIMIT", 0):
                    measure(args)
                return

            # This control changes only the scalar SELECT compilation step.
            # Keep the same filter construction, adapters and driver.
            def compile_scalar(cache, compiler, *, exists, build):
                statement = build()
                sql, params = statement.as_sql()
                return sql, params, statement.select[0][0]

            with patch.object(async_orm.SelectCache, "scalar", compile_scalar):
                measure(args)
        else:
            measure(args)
    finally:
        connection_created.disconnect(track)
        for wrapper in opened:
            if wrapper.connection is not None:
                wrapper.inc_thread_sharing()
                try:
                    wrapper.close()
                finally:
                    wrapper.dec_thread_sharing()
        connection.creation.destroy_test_db(original_name, verbosity=0)


if __name__ == "__main__":
    main()
