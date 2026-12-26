"""Measure HTTP through Bolt or Django ASGI against a disposable PostgreSQL database.

Set DJANGO_BOLT_TEST_POSTGRES_DSN to a 127.0.0.1 server with CREATEDB privileges.
For an explicitly selected remote test server, pass --remote-db and set
DJANGO_BOLT_BENCH_REMOTE_DSN instead. Use a dedicated test role with CREATEDB.
Add --create to issue POSTs and check the committed rows after the run.
Use --locked-update to compare an atomic read-modify-save with Django's
synchronous transaction in a single sync_to_async call per request.
--db-delay-ms adds an emulated round-trip delay via a local proxy process.
This models added latency only, without external traffic or bandwidth limits.
Run with the built wheel installed. Repeat with --no-native for Django's
builder on the loop and --django for Django's regular async ORM.
Use --asgi for a Django ASGI application on Uvicorn. With --django the worker
does not import Bolt. To reuse connections in this control, add --django-pool 4.
Use --workload reads to compare regular Django with registering django_bolt.orm.
Use --prebuilt to extend an unevaluated Django QuerySet created before startup.
Use --prebuilt-filters to prepare a fully filtered queryset for each key with
--workload joined, ranked, sliced, grouped or annotated. This implies --prebuilt.
With --workload ranked, read the highest-ranked item in each group as of a
fixed ID cutoff. Add --prebuilt to prepare the filter and ordering at startup.
Use --server-binding to bind parameters on PostgreSQL. Set --prepare-threshold
separately to measure prepared statements.
Use --workload mixed for 3 point reads, 2 joins, 1 annotation, 1 grouped
aggregate and 1 atomic counter increment per 8 requests per client.
Each client sends one request at a time over a persistent HTTP/1.1 connection.
For named workloads, clients start at different points in the full key rotation.
For Bolt, --processes starts separate Linux workers and --workers sets the
threads in each process. Both default to one. Linux CPU and connection counts
use ascending worker PID order. Summed RSS counts shared pages in each worker.
Total proportional set size (PSS) includes the supervisor and splits shared pages
between processes. It is null when Linux does not expose smaps_rollup.
Add --no-access-log to suppress Bolt's successful request lines. Uvicorn
already disables its access log in the Django control.
JSON lines report successful requests and nearest-rank percentiles. A failed
request or incorrect payload aborts the run. RSS measurements require Linux.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import multiprocessing
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

HOST = "127.0.0.1"
ROWS = 128
MIX = ("group", "joined", "annotated", "group", "grouped", "joined", "group", "increment")
MIXES = {"mixed": MIX, "reads": (*MIX[:-1], "group")}
FILTERED_READS = ("joined", "annotated", "grouped", "ranked", "sliced")
urlpatterns = []


async def relay(reader, writer, delay):
    # Receive while earlier packets are in flight, so a pipeline of statements
    # pays transit latency without serializing each read behind the previous one.
    loop = asyncio.get_running_loop()
    pending = asyncio.Queue(maxsize=64)

    async def receive():
        while True:
            data = await reader.read(65536)
            await pending.put((loop.time() + delay, data))
            if not data:
                break

    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(receive())
        while True:
            ready, data = await pending.get()
            if ready > loop.time():
                await asyncio.sleep(ready - loop.time())
            if not data:
                writer.write_eof()
                return
            writer.write(data)
            await writer.drain()


def run_proxy(listener, port, delay):
    async def forward(client_reader, client_writer):
        try:
            db_reader, db_writer = await asyncio.open_connection(HOST, port)
            try:
                async with asyncio.TaskGroup() as tasks:
                    tasks.create_task(relay(client_reader, db_writer, delay))
                    tasks.create_task(relay(db_reader, client_writer, delay))
            finally:
                db_writer.close()
        finally:
            client_writer.close()

    async def start():
        async with await asyncio.start_server(forward, sock=listener) as server:
            await server.serve_forever()

    asyncio.run(start())


@contextmanager
def database_link(dsn, delay_ms):
    if not delay_ms:
        yield dsn
        return
    params = conninfo_to_dict(dsn)
    # asyncio only sets TCP_NODELAY on accepted sockets with an explicit
    # TCP protocol. Otherwise Nagle's algorithm and delayed ACKs can add
    # roughly 40 ms to pipelined replies, dwarfing the requested delay.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP) as listener:
        listener.bind((HOST, 0))
        listener.listen()
        port = listener.getsockname()[1]
        proxy = multiprocessing.get_context("spawn").Process(
            target=run_proxy, args=(listener, int(params["port"]), delay_ms / 2000), daemon=True
        )
        proxy.start()
        try:
            yield make_conninfo(dsn, port=port)
        finally:
            proxy.terminate()
            proxy.join()


def serve_asgi(port, routes):
    """Use Django's request lifecycle, URL resolver and JSON response on asyncio."""
    import uvicorn  # noqa: PLC0415
    from django.core.asgi import get_asgi_application  # noqa: PLC0415
    from django.http import JsonResponse  # noqa: PLC0415
    from django.urls import path  # noqa: PLC0415

    def view(handler):
        async def endpoint(request, pk):
            response = JsonResponse(await handler(pk))
            response["Content-Length"] = str(len(response.content))
            return response

        return endpoint

    urlpatterns.extend(path(f"{name}/<int:pk>", view(handler)) for name, handler in routes.items())
    uvicorn.run(
        get_asgi_application(), host=HOST, port=port, loop="asyncio", http="h11", lifespan="off", access_log=False
    )


def filtered_handler(model, workload):
    """Build each key's concrete Django query before the server starts."""
    from django.db.models import Count, F, Max  # noqa: PLC0415
    from django.db.models.sql.query import Query  # noqa: PLC0415

    def prepare(pk):
        if workload == "joined":
            return model.objects.filter(group__name=f"group-{pk}").select_related("group")
        # The same five-batch snapshot as the ranked workload.
        selected = model.objects.filter(group_id=pk, pk__lte=5 * ROWS)
        if workload == "sliced":
            return selected.order_by("-pk")
        if workload == "ranked":
            return selected.order_by("-rank")
        if workload == "grouped":
            return selected.values("group_id").annotate(size=Count("id"), highest=Max("rank"))
        if workload == "annotated":
            return selected.annotate(score=F("rank") + 1).values("id", "score")
        raise ValueError(workload)

    sources = {pk: prepare(pk) for pk in range(1, ROWS + 1)}
    for source in sources.values():
        if type(query := source.query) is not Query or not query.where.children or source._result_cache is not None:
            raise RuntimeError("Expected an unevaluated, filtered Django QuerySet")

    async def sliced(pk: int):
        selected = sources[pk].all()[1:4]
        return {"rows": [{"id": row.pk, "group_id": row.group_id, "rank": row.rank} async for row in selected]}

    async def joined(pk: int):
        row = await sources[pk].aget(pk=pk)
        return {"id": row.pk, "name": row.group.name, "rank": row.rank}

    async def ranked(pk: int):
        row = await sources[pk].afirst()
        return {"id": row.pk, "group_id": row.group_id, "rank": row.rank}

    async def grouped(pk: int):
        return await sources[pk].aget()

    async def annotated(pk: int):
        return await sources[pk].aget(pk=pk + 2 * ROWS)

    return {"sliced": sliced, "joined": joined, "ranked": ranked, "grouped": grouped, "annotated": annotated}[workload]


def serve(dsn, args):
    import django  # noqa: PLC0415
    from django.conf import settings  # noqa: PLC0415
    from django.core.management import call_command  # noqa: PLC0415

    database = os.environ["DJANGO_BOLT_BENCH_DATABASE"]
    use_django, create, locked = args.django, args.create, args.locked_update
    writes = create or locked or args.workload in ("mixed", "increment")
    if not re.fullmatch(r"bolt_http_[0-9a-f]{16}", database):
        raise RuntimeError("Expected a disposable benchmark database")
    params = conninfo_to_dict(dsn)
    options = {k: v for k, v in params.items() if k != "dbname"}
    if args.server_binding:
        options.update(server_side_binding=True, prepare_threshold=args.prepare_threshold)
    apps = ["django.contrib.contenttypes", "django.contrib.auth"]
    config = {}
    if args.asgi:
        if use_django:
            if args.django_pool:
                options["pool"] = {"min_size": args.django_pool, "max_size": args.django_pool}
        else:
            apps.append("django_bolt.orm")
            if args.no_native:
                config["BOLT_ASYNC_ORM_NATIVE"] = False
            if writes:
                config["BOLT_ASYNC_ORM_WRITES_ON_LOOP"] = True
    else:
        apps.append("django_bolt")
        config = {
            "BOLT_API": [f"{__name__}:api"],
            "BOLT_ASYNC_ORM_ON_LOOP": not use_django,
            "BOLT_ASYNC_ORM_NATIVE": not (use_django or args.no_native),
            "BOLT_ASYNC_ORM_WRITES_ON_LOOP": writes and not use_django,
        }
    settings.configure(
        SECRET_KEY=secrets.token_hex(),
        ROOT_URLCONF=__name__,
        ALLOWED_HOSTS=[HOST],
        INSTALLED_APPS=apps,
        DATABASES={
            "default": {
                "ENGINE": "django.db.backends.postgresql",
                "NAME": database,
                "USER": params.pop("user", ""),
                "PASSWORD": params.pop("password", ""),
                "HOST": params.pop("host", ""),
                "PORT": params.pop("port", ""),
                "OPTIONS": options,
            }
        },
        **config,
    )
    django.setup()
    if args.no_access_log and not args.asgi:
        # The Rust access logger reads the level at startup. BoltAPI's
        # enable_logging switch controls exception logging and path filters.
        logging.getLogger("django.server").setLevel(logging.WARNING)
    from asgiref.sync import sync_to_async  # noqa: PLC0415
    from django.contrib.auth.models import Group  # noqa: PLC0415
    from django.db import connections, models, transaction  # noqa: PLC0415

    if args.asgi and use_django:
        if "django_bolt" in sys.modules:
            raise RuntimeError("Unexpected Bolt import in plain Django control")
    else:
        from django_bolt import async_orm  # noqa: PLC0415

        if args.asgi and not async_orm.enabled:
            raise RuntimeError("Django did not activate the loop ORM")

    with connections["default"].cursor() as cursor:
        cursor.execute("SELECT current_database()")
        if cursor.fetchone() != (database,):
            raise RuntimeError("Refusing to migrate a different database")
    call_command("migrate", interactive=False, verbosity=0)
    if locked:
        Group.objects.bulk_create([Group(pk=i, name=f"{i}-0") for i in range(1, ROWS + 1)])
    elif not create:
        Group.objects.bulk_create([Group(pk=i, name=f"group-{i}") for i in range(1, ROWS + 1)])
    if args.workload:

        class Item(models.Model):
            group = models.ForeignKey(Group, on_delete=models.CASCADE)
            rank = models.IntegerField()
            hits = models.BigIntegerField(default=0)

            class Meta:
                app_label = "bench"

        with connections["default"].schema_editor() as editor:
            editor.create_model(Item)
        Item.objects.bulk_create(
            [Item(pk=i + j * ROWS, group_id=i, rank=i + j) for j in range(8) for i in range(1, ROWS + 1)]
        )
    connections.close_all()

    def query_source(model):
        # A synchronous helper or a module can supply a Django query before
        # the worker loop exists. Resolve its representation without a fetch.
        if not args.prebuilt:
            return model.objects
        base = model.objects.all()
        _ = base.query
        return base

    groups = query_source(Group)

    async def group(pk: int):
        if not args.asgi and async_orm.enabled == use_django:
            raise RuntimeError("Unexpected async ORM mode")
        row = await groups.aget(pk=pk)
        return {"id": row.pk, "name": row.name}

    operations = {}
    if args.prebuilt_filters:
        operations[args.workload] = filtered_handler(Item, args.workload)
    elif args.workload:
        items = query_source(Item)

        async def joined(pk: int):
            row = await items.select_related("group").aget(pk=pk, group__name=f"group-{pk}")
            return {"id": row.pk, "name": row.group.name, "rank": row.rank}

        async def annotated(pk: int):
            row = await items.annotate(score=models.F("rank") + 1).values("id", "score").aget(pk=pk)
            return row

        async def grouped(pk: int):
            selected = items.filter(group_id=pk).values("group_id")
            return await selected.annotate(size=models.Count("id"), highest=models.Max("rank")).aget()

        async def update(pk: int):
            count = await items.filter(pk=pk).aupdate(hits=models.F("hits") + 1)
            return {"id": pk, "updated": count}

        operations.update(joined=joined, annotated=annotated, grouped=grouped, increment=update)

        if args.workload == "ranked":
            # Only the first five of eight batches existed at this cutoff.
            def snapshot():
                return items.filter(pk__lte=5 * ROWS).order_by("-rank")

            prepared = snapshot() if args.prebuilt else None

            async def ranked(pk: int):
                source = prepared if prepared is not None else snapshot()
                row = await source.filter(group_id=pk).afirst()
                return {"id": row.pk, "group_id": row.group_id, "rank": row.rank}

            operations["ranked"] = ranked

    def increment(row):
        value = int(row.name.split("-")[1]) + 1
        row.name = f"{row.pk}-{value}"
        return value

    @sync_to_async
    def on_thread(pk):
        with transaction.atomic():
            row = groups.select_for_update().get(pk=pk)
            value = increment(row)
            row.save(update_fields=["name"])
            return value

    async def write_group(key: int):
        if not args.asgi and async_orm.enabled == use_django:
            raise RuntimeError("Unexpected async ORM mode")
        if locked:
            pk = (key - 1) % ROWS + 1
            if use_django:
                value = await on_thread(pk)
            else:
                async with async_orm.atomic():
                    row = await groups.select_for_update().aget(pk=pk)
                    value = increment(row)
                    await row.asave(update_fields=["name"])
            return {"id": pk, "value": value}
        if not create:
            raise RuntimeError("No write benchmark requested")
        # create() sets _for_write on its own QuerySet.
        source = groups.all() if args.prebuilt else groups
        row = await source.acreate(name=f"group-{key}")
        return {"id": row.pk, "name": row.name}

    if args.asgi:
        serve_asgi(args.worker_port, {"groups": write_group if create or locked else group, **operations})
        return

    from django_bolt import BoltAPI  # noqa: PLC0415

    api = BoltAPI(enable_logging=False)
    sys.modules[__name__].api = api
    api.get("/groups/{pk}")(group)
    api.post("/groups/{key}", status_code=200)(write_group)
    for name, handler in operations.items():
        path = f"/{name}/{{pk}}"
        if name == "increment":
            api.post(path, status_code=200)(handler)
        else:
            api.get(path)(handler)
    if args.processes > 1:
        # Probe the same TCP connections before the warmup. A keep-alive
        # connection stays with the process that accepted it.
        @api.get("/worker")
        def worker():
            return {"pid": os.getpid()}

    call_command(
        "runbolt",
        "--no-admin",
        "--host",
        HOST,
        "--port",
        str(args.worker_port),
        "--processes",
        str(args.processes),
        "--workers",
        str(args.workers),
    )


REQUESTS = [
    f"GET /groups/{i} HTTP/1.1\r\nHost: {HOST}\r\nConnection: keep-alive\r\n\r\n".encode() for i in range(1, ROWS + 1)
]


def workload_requests(workload=None, *, prebuilt_filters=False):
    """Build all request and response pairs outside the timed section."""
    pairs = {}
    for pk in range(1, ROWS + 1):
        responses = (
            ("group", {"id": pk, "name": f"group-{pk}"}),
            ("joined", {"id": pk, "name": f"group-{pk}", "rank": pk}),
            ("annotated", {"id": pk, "score": pk + 1}),
            ("grouped", {"group_id": pk, "size": 8, "highest": pk + 7}),
            ("increment", {"id": pk, "updated": 1}),
        )
        if workload == "ranked":
            # The fifth batch wins. Dropping the cutoff returns the eighth,
            # and dropping the ordering makes first() choose the first batch.
            responses = (("ranked", {"id": pk + 4 * ROWS, "group_id": pk, "rank": pk + 4}),)
        elif workload == "sliced":
            rows = [{"id": pk + j * ROWS, "group_id": pk, "rank": pk + j} for j in (3, 2, 1)]
            responses = (("sliced", {"rows": rows}),)
        elif prebuilt_filters and workload == "grouped":
            responses = (("grouped", {"group_id": pk, "size": 5, "highest": pk + 4}),)
        elif prebuilt_filters and workload == "annotated":
            responses = (("annotated", {"id": pk + 2 * ROWS, "score": pk + 3}),)
        for op, expected in responses:
            if op == "group":
                request = REQUESTS[pk - 1]
            else:
                method = "POST" if op == "increment" else "GET"
                request = (
                    f"{method} /{op}/{pk} HTTP/1.1\r\nHost: {HOST}\r\nConnection: keep-alive\r\nContent-Length: 0\r\n\r\n"
                ).encode()
            pairs[op, pk] = request, expected
    return pairs


async def client(reader, writer, offset, deadline, samples, keys, args, pairs):
    mix = MIXES.get(args.workload, (args.workload,))
    while time.perf_counter() < deadline:
        index = offset % ROWS
        if args.workload:
            op = mix[offset % len(mix)]
            # Rotate keys across mixes so every operation touches every group.
            key = next(keys) - 1 if op == "increment" else offset + offset // len(MIX)
            pk = key % ROWS + 1
            request, expected = pairs[op, pk]
        elif keys is None:
            request = REQUESTS[index]
        else:
            key = next(keys)
            request = (
                f"POST /groups/{key} HTTP/1.1\r\nHost: {HOST}\r\nConnection: keep-alive\r\nContent-Length: 0\r\n\r\n"
            ).encode()
        started = time.perf_counter_ns()
        writer.write(request)
        async with asyncio.timeout(30):
            headers = await reader.readuntil(b"\r\n\r\n")
            length = headers.lower().partition(b"\r\ncontent-length:")[2].partition(b"\r\n")[0]
            if not headers.startswith(b"HTTP/1.1 200 ") or not length:
                raise RuntimeError(f"Expected a length-delimited HTTP 200 response, got {headers[:200]!r}")
            payload = await reader.readexactly(int(length))
        elapsed = time.perf_counter_ns() - started
        row = json.loads(payload)
        if args.workload:
            if row != expected:
                raise RuntimeError(f"Incorrect response for {op} {pk}: {payload[:200]!r}")
        elif args.locked_update:
            if row["id"] != (key - 1) % ROWS + 1 or type(row["value"]) is not int or row["value"] < 1:
                raise RuntimeError(f"Incorrect locked UPDATE response: {payload[:200]!r}")
        elif keys is not None:
            if type(row.get("id")) is not int or row["id"] <= 0 or row["name"] != f"group-{key}":
                raise RuntimeError(f"Incorrect INSERT response: {payload[:200]!r}")
        elif row != {"id": index + 1, "name": f"group-{index + 1}"}:
            raise RuntimeError(f"Incorrect response for group {index + 1}: {payload[:200]!r}")
        samples.append(elapsed)
        offset += 1


async def worker_pid(reader, writer):
    """Identify the process serving this connection, outside the timed trial."""
    writer.write(f"GET /worker HTTP/1.1\r\nHost: {HOST}\r\nConnection: keep-alive\r\n\r\n".encode())
    async with asyncio.timeout(30):
        headers = await reader.readuntil(b"\r\n\r\n")
        length = headers.lower().partition(b"\r\ncontent-length:")[2].partition(b"\r\n")[0]
        if not headers.startswith(b"HTTP/1.1 200 ") or not length:
            raise RuntimeError(f"Worker probe failed: {headers[:200]!r}")
        pid = json.loads(await reader.readexactly(int(length)))["pid"]
        if type(pid) is not int or pid <= 0:
            raise RuntimeError("Invalid worker PID")
        return pid


def worker_usage(pids):
    """Read the serving processes only. The supervisor does no request work."""
    if not Path("/proc/self/stat").is_file():
        return None, None
    rss_kib = 0
    ticks = []
    for pid in pids:
        proc = Path(f"/proc/{pid}")
        fields = (proc / "stat").read_text().rsplit(")", 1)[1].split()
        ticks.append(int(fields[11]) + int(fields[12]))  # utime and stime include every thread.
        for line in (proc / "status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                rss_kib += int(line.split()[1])
                break
    return round(rss_kib / 1024, 2), ticks


def total_pss(pids):
    """Measure the server including its supervisor outside the timed batch."""
    kib = 0
    for pid in pids:
        try:
            lines = Path(f"/proc/{pid}/smaps_rollup").read_text().splitlines()
        except OSError:
            return None
        for line in lines:
            if line.startswith("Pss:"):
                kib += int(line.split()[1])
                break
        else:
            return None
    return round(kib / 1024, 2)


async def measure(port, pids, parent, count, args, keys):
    sockets = []
    pairs = workload_requests(args.workload, prebuilt_filters=args.prebuilt_filters) if args.workload else None

    async def batch(duration, samples):
        deadline = time.perf_counter() + duration
        async with asyncio.TaskGroup() as tasks:
            for i, (reader, writer) in enumerate(sockets):
                # Stagger the mix as well as the keys. Adjacent offsets alone
                # send all clients through nearly the same keys in short runs.
                offset = (i * ROWS // count) * len(MIX) + i % len(MIX) if args.workload else i
                tasks.create_task(client(reader, writer, offset, deadline, samples, keys, args, pairs))

    try:
        for _ in range(count):
            sockets.append(await asyncio.open_connection(HOST, port))
        connections = dict.fromkeys(pids, 0)
        if args.processes > 1:
            async with asyncio.TaskGroup() as tasks:
                probes = [tasks.create_task(worker_pid(reader, writer)) for reader, writer in sockets]
            for probe in probes:
                connections[probe.result()] += 1
        else:
            connections[pids[0]] = count
        if args.warmup:
            await batch(args.warmup, [])
        samples = []
        server_pids = {parent, *pids}
        pss_before = total_pss(server_pids)
        before, start_ticks = worker_usage(pids)
        start = time.perf_counter()
        await batch(args.duration, samples)
        elapsed = time.perf_counter() - start
        after, end_ticks = worker_usage(pids)
        pss_after = total_pss(server_pids)
    finally:
        for _, writer in sockets:
            writer.close()
        await asyncio.gather(*(writer.wait_closed() for _, writer in sockets))

    cpu = None
    if start_ticks is not None and end_ticks is not None:
        clock = os.sysconf("SC_CLK_TCK")
        cpu = [(end - start) / clock for start, end in zip(start_ticks, end_ticks, strict=True)]
    samples.sort()
    if not samples:
        raise RuntimeError("Increase --duration to allow at least one request")
    return {
        "server": "django-asgi" if args.asgi else "bolt",
        "access_log": not (args.asgi or args.no_access_log),
        "django_pool": args.django_pool,
        "mode": "django" if args.django else "loop",
        "native": not (args.django or args.no_native),
        "prebuilt": args.prebuilt,
        **({"prebuilt_filters": True} if args.prebuilt_filters else {}),
        "server_binding": args.server_binding,
        "prepare_threshold": args.prepare_threshold,
        "operation": args.workload or ("locked_update" if args.locked_update else "acreate" if args.create else "aget"),
        "remote_db": args.remote_db,
        "emulated_db_rtt_ms": args.db_delay_ms,
        "processes": args.processes,
        "workers_per_process": args.workers,
        "worker_connections": list(connections.values()),
        "worker_cpu_seconds": cpu,
        "server_cpu_seconds": round(sum(cpu), 6) if cpu else None,
        "concurrency": count,
        "requests": len(samples),
        "errors": 0,
        "seconds": round(elapsed, 3),
        "requests_per_second": round(len(samples) / elapsed, 1),
        **{f"p{p}_ms": round(samples[math.ceil(len(samples) * p / 100) - 1] / 1e6, 3) for p in (50, 95, 99)},
        "server_rss_before_mib": before,
        "server_rss_after_mib": after,
        "total_pss_before_mib": pss_before,
        "total_pss_after_mib": pss_after,
    }


async def benchmark(process, port, args):
    ready = set()
    async with asyncio.timeout(60):
        # A successful connect only proves that one listener is ready.
        while len(ready) < args.processes:
            if process.poll() is not None:
                raise RuntimeError(f"HTTP worker exited with code {process.returncode}")
            try:
                reader, writer = await asyncio.open_connection(HOST, port)
            except ConnectionRefusedError:
                await asyncio.sleep(0.05)
                continue
            try:
                ready.add(await worker_pid(reader, writer) if args.processes > 1 else process.pid)
            finally:
                writer.close()
                await writer.wait_closed()
            if len(ready) < args.processes:
                await asyncio.sleep(0.01)
    writes = args.create or args.locked_update or args.workload in ("mixed", "increment")
    keys = iter(range(1, sys.maxsize)) if writes else None
    for count in args.concurrency:
        print(json.dumps(await measure(port, sorted(ready), process.pid, count, args, keys)), flush=True)
    return next(keys) - 1 if keys is not None else None


def stop(signum, frame):
    # Unwind the worker, proxy, and database contexts on SIGTERM as on Ctrl-C.
    raise SystemExit(128 + signum)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--django", action="store_true", help="Turn off BOLT_ASYNC_ORM_ON_LOOP")
    modes.add_argument("--no-native", action="store_true", help="Keep Django's builder with on-loop execution")
    parser.add_argument("--prebuilt", action="store_true", help="Start requests from a prebuilt Django QuerySet")
    parser.add_argument(
        "--prebuilt-filters",
        action="store_true",
        help="Build one filtered QuerySet per key at startup (implies --prebuilt)",
    )
    parser.add_argument("--asgi", action="store_true", help="Run a standard Django ASGI worker on Uvicorn and asyncio")
    parser.add_argument("--django-pool", type=int, help="Size of Django's psycopg pool with --asgi --django")
    parser.add_argument("--processes", type=int, default=1, help="Bolt server processes on Linux")
    parser.add_argument("--workers", type=int, default=1, help="Actix threads per Bolt process")
    parser.add_argument("--no-access-log", action="store_true", help="Suppress successful access lines on Bolt")
    parser.add_argument("--server-binding", action="store_true", help="Enable PostgreSQL server-side binding")
    parser.add_argument("--prepare-threshold", type=int, help="Number of executions before preparing a statement")
    parser.add_argument("--remote-db", action="store_true", help="Use DJANGO_BOLT_BENCH_REMOTE_DSN")
    operations = parser.add_mutually_exclusive_group()
    operations.add_argument("--locked-update", action="store_true", help="Benchmark locked read, increment and save")
    operations.add_argument("--create", action="store_true", help="Benchmark one Group.acreate() per HTTP POST")
    operations.add_argument("--workload", choices=(*FILTERED_READS, "increment", *MIXES))
    parser.add_argument("--duration", type=float, default=10, help="Timed seconds per concurrency level")
    parser.add_argument("--warmup", type=float, default=2, help="Warmup seconds per level")
    parser.add_argument("--concurrency", type=int, nargs="+", default=[64, 128, 256])
    parser.add_argument("--db-delay-ms", type=float, default=0, help="Emulated PostgreSQL round-trip delay in ms")
    parser.add_argument("--worker-port", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.prebuilt_filters:
        if args.workload not in FILTERED_READS:
            parser.error(f"--prebuilt-filters requires --workload from {', '.join(FILTERED_READS)}")
        args.prebuilt = True
    elif args.workload == "sliced":
        parser.error("--workload sliced requires --prebuilt-filters")
    if args.prepare_threshold is not None and (not args.server_binding or args.prepare_threshold < 0):
        parser.error("--prepare-threshold requires --server-binding and a non-negative count")
    if args.processes < 1 or not 1 <= args.workers <= 512:
        parser.error("Use a positive process count and 1 to 512 workers")
    if args.asgi and (args.processes != 1 or args.workers != 1):
        parser.error("--asgi runs one Uvicorn worker")
    if args.processes > 1 and not sys.platform.startswith("linux"):
        parser.error("--processes requires Linux SO_REUSEPORT load balancing")
    if args.django_pool is not None and not (args.asgi and args.django and args.django_pool > 0):
        parser.error("--django-pool requires a positive size and --asgi --django")
    if not (0 < args.duration < math.inf and 0 <= args.warmup < math.inf and min(args.concurrency) >= 1):
        parser.error("Use positive duration and concurrency, and non-negative warmup")
    variable = "DJANGO_BOLT_BENCH_REMOTE_DSN" if args.remote_db else "DJANGO_BOLT_TEST_POSTGRES_DSN"
    dsn = os.environ.get(variable)
    if not dsn:
        parser.error(f"Set {variable} for a disposable test database")
    if not math.isfinite(args.db_delay_ms) or args.db_delay_ms < 0:
        parser.error("Use a non-negative, finite --db-delay-ms")
    params = conninfo_to_dict(dsn)
    if params.get("service") or os.environ.get("PGSERVICE"):
        parser.error("A PostgreSQL service override is not supported")
    host = params.get("host", "")
    port = params.get("port", "5432")
    if not port.isdecimal() or not 1 <= int(port) <= 65535:
        parser.error("Use a single PostgreSQL port")
    if args.remote_db:
        if args.db_delay_ms:
            parser.error("The latency proxy only works on the local database")
        if not host or "," in host or host.startswith("/") or params.get("hostaddr") or os.environ.get("PGHOSTADDR"):
            parser.error("Use a single explicit TCP host without a hostaddr override")
        dsn = make_conninfo(dsn, port=port)
    else:
        if host != HOST or params.get("hostaddr", HOST) != HOST:
            parser.error("Use a local DSN with host=127.0.0.1 or explicitly select --remote-db")
        dsn = make_conninfo(dsn, hostaddr=HOST, port=port)
    if args.worker_port:
        serve(dsn, args)
        return

    signal.signal(signal.SIGTERM, stop)
    with socket.socket() as sock:
        sock.bind((HOST, 0))
        port = sock.getsockname()[1]
    command = [sys.executable, __file__, "--worker-port", str(port)]
    command.extend(("--processes", str(args.processes), "--workers", str(args.workers)))
    if args.no_access_log:
        command.append("--no-access-log")
    if args.server_binding:
        command.append("--server-binding")
        if args.prepare_threshold is not None:
            command.extend(("--prepare-threshold", str(args.prepare_threshold)))
    if args.asgi:
        command.append("--asgi")
    if args.django_pool:
        command.extend(("--django-pool", str(args.django_pool)))
    if args.django:
        command.append("--django")
    if args.no_native:
        command.append("--no-native")
    if args.prebuilt:
        command.append("--prebuilt")
    if args.prebuilt_filters:
        command.append("--prebuilt-filters")
    if args.workload:
        command.extend(("--workload", args.workload))
    if args.remote_db:
        command.append("--remote-db")
    if args.create:
        command.append("--create")
    if args.locked_update:
        command.append("--locked-update")
    database = f"bolt_http_{secrets.token_hex(8)}"
    with psycopg.connect(dsn, autocommit=True) as admin, tempfile.TemporaryFile() as log:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
        try:
            with (
                database_link(dsn, args.db_delay_ms) as worker_dsn,
                subprocess.Popen(
                    command,
                    env={
                        **os.environ,
                        "DJANGO_BOLT_BENCH_DATABASE": database,
                        variable: worker_dsn,
                    },
                    stdout=log,
                    stderr=subprocess.STDOUT,
                ) as process,
            ):
                try:
                    changes = asyncio.run(benchmark(process, port, args))
                    if changes is not None:
                        with psycopg.connect(dsn, dbname=database) as check:
                            if args.workload:
                                runs, extra = divmod(changes, ROWS)
                                expected = {i: runs + (i <= extra) for i in range(1, ROWS + 1)}
                                if (
                                    dict(check.execute("SELECT id, hits FROM bench_item WHERE id <= %s", (ROWS,)))
                                    != expected
                                ):
                                    raise RuntimeError("Incorrect committed increments including warmup")
                                if check.execute("SELECT SUM(hits) FROM bench_item").fetchone() != (changes,):
                                    raise RuntimeError("Unexpected committed increments outside the selected rows")
                            elif args.locked_update:
                                runs, extra = divmod(changes, ROWS)
                                expected = {i: f"{i}-{runs + (i <= extra)}" for i in range(1, ROWS + 1)}
                                if dict(check.execute("SELECT id, name FROM auth_group")) != expected:
                                    raise RuntimeError("Incorrect committed counters including warmup")
                            elif check.execute("SELECT COUNT(*) FROM auth_group").fetchone() != (changes,):
                                raise RuntimeError("Unexpected committed row count including warmup")
                except Exception:
                    log.seek(0)
                    sys.stderr.buffer.write(log.read()[-4096:])
                    raise
                finally:
                    process.terminate()
                    try:
                        process.wait(timeout=40 if args.processes > 1 else 10)
                    except subprocess.TimeoutExpired:
                        process.kill()
        finally:
            admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(database)))


if __name__ == "__main__":
    main()
