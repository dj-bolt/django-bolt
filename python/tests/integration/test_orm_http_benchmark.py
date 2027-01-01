"""Run the benchmark with real workers and a disposable local PostgreSQL database."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

BENCHMARK = Path(__file__).resolve().parents[2] / "benchmark" / "async_orm_http.py"


@pytest.mark.server_integration
@pytest.mark.postgres
@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux balances SO_REUSEPORT connections.")
@pytest.mark.parametrize("binding", [False, True])
def test_multiprocess_benchmark_counts_connections_and_worker_cpu(binding):
    dsn = os.environ.get("DJANGO_BOLT_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Set DJANGO_BOLT_TEST_POSTGRES_DSN to run the PostgreSQL tests.")
    from psycopg.conninfo import conninfo_to_dict  # noqa: PLC0415

    if conninfo_to_dict(dsn).get("host") != "127.0.0.1":
        pytest.skip("The benchmark needs a local PostgreSQL server.")
    output = subprocess.check_output(
        [
            sys.executable,
            str(BENCHMARK),
            "--no-access-log",
            *(["--server-binding", "--prepare-threshold", "0"] if binding else []),
            "--processes",
            "2",
            "--workers",
            "1",
            "--workload",
            "mixed",
            "--concurrency",
            "1",
            "32",
            "--warmup",
            "0.1",
            "--duration",
            "0.2",
        ],
        text=True,
        timeout=90,
    )
    one, many = map(json.loads, output.splitlines())
    # An idle worker must stay in the report. The client keeps each connection.
    assert sorted(one["worker_connections"]) == [0, 1]
    for result, clients in ((one, 1), (many, 32)):
        assert result["processes"] == 2
        assert result["workers_per_process"] == 1
        assert result["access_log"] is False
        assert result["server_binding"] is binding
        assert result["prepare_threshold"] == (0 if binding else None)
        assert result["requests"] > 0 and result["errors"] == 0
        assert result["concurrency"] == sum(result["worker_connections"]) == clients
        cpu = result["worker_cpu_seconds"]
        assert len(cpu) == 2
        assert result["server_cpu_seconds"] == pytest.approx(sum(cpu))
        assert result["server_rss_before_mib"] > 0 and result["server_rss_after_mib"] > 0
        for field in ("total_pss_before_mib", "total_pss_after_mib"):
            # Some Linux containers restrict access to other processes' memory maps.
            assert result[field] is None or result[field] > 0


@pytest.mark.server_integration
@pytest.mark.postgres
@pytest.mark.parametrize("native", [False, True])
def test_prebuilt_benchmark_extends_shared_querysets(native):
    dsn = os.environ.get("DJANGO_BOLT_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Set DJANGO_BOLT_TEST_POSTGRES_DSN to run the PostgreSQL tests.")
    from psycopg.conninfo import conninfo_to_dict  # noqa: PLC0415

    if conninfo_to_dict(dsn).get("host") != "127.0.0.1":
        pytest.skip("The benchmark needs a local PostgreSQL server.")
    # Each response and the database counters are verified inside the benchmark.
    output = subprocess.check_output(
        [
            sys.executable,
            str(BENCHMARK),
            "--prebuilt",
            "--no-access-log",
            *([] if native else ["--no-native"]),
            "--workload",
            "mixed",
            "--concurrency",
            "8",
            "--warmup",
            "0.1",
            "--duration",
            "0.2",
        ],
        text=True,
        timeout=90,
    )
    result = json.loads(output)
    assert result["prebuilt"] is True
    assert result["native"] is native
    assert result["operation"] == "mixed"
    assert result["requests"] >= 8
    assert result["errors"] == 0


@pytest.mark.server_integration
@pytest.mark.postgres
@pytest.mark.parametrize("prepared", [False, True])
def test_ranked_reads_keep_the_cutoff_and_descending_order(prepared):
    dsn = os.environ.get("DJANGO_BOLT_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Set DJANGO_BOLT_TEST_POSTGRES_DSN to run the PostgreSQL tests.")
    from psycopg.conninfo import conninfo_to_dict  # noqa: PLC0415

    if conninfo_to_dict(dsn).get("host") != "127.0.0.1":
        pytest.skip("The benchmark needs a local PostgreSQL server.")
    # The handler must yield batch five. Without the original predicate it
    # yields batch eight, and Django's default first() would return batch one.
    output = subprocess.check_output(
        [
            sys.executable,
            str(BENCHMARK),
            *(["--prebuilt"] if prepared else []),
            "--workload",
            "ranked",
            "--no-access-log",
            "--concurrency",
            "8",
            "--warmup",
            "0.1",
            "--duration",
            "0.2",
        ],
        text=True,
        timeout=90,
    )
    result = json.loads(output)
    assert result["operation"] == "ranked"
    assert result["prebuilt"] is prepared
    assert result["requests"] >= 8
    assert result["errors"] == 0


@pytest.mark.server_integration
@pytest.mark.postgres
@pytest.mark.parametrize(
    ("workload", "flags"),
    [
        ("sliced", ()),
        ("joined", ()),
        ("ranked", ()),
        ("grouped", ()),
        ("annotated", ()),
        ("sliced", ("--django",)),
        ("joined", ("--no-native",)),
    ],
)
def test_prebuilt_filters_read_fresh_rows_for_each_key(workload, flags):
    dsn = os.environ.get("DJANGO_BOLT_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Set DJANGO_BOLT_TEST_POSTGRES_DSN to run the PostgreSQL tests.")
    from psycopg.conninfo import conninfo_to_dict  # noqa: PLC0415

    if conninfo_to_dict(dsn).get("host") != "127.0.0.1":
        pytest.skip("The benchmark needs a local PostgreSQL server.")
    output = subprocess.check_output(
        [
            sys.executable,
            str(BENCHMARK),
            "--prebuilt-filters",
            "--workload",
            workload,
            *flags,
            "--no-access-log",
            "--concurrency",
            "8",
            "--warmup",
            "0.1",
            "--duration",
            "0.2",
        ],
        text=True,
        timeout=90,
    )
    result = json.loads(output)
    assert result["prebuilt"] is result["prebuilt_filters"] is True
    assert result["operation"] == workload
    assert result["native"] is (not flags)
    assert result["mode"] == ("django" if "--django" in flags else "loop")
    assert result["requests"] >= 8 and result["errors"] == 0
