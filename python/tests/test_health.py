"""Tests for Django-Bolt health check system."""

import asyncio
import concurrent.futures
import time
from enum import Enum

import pytest
from asgiref.sync import sync_to_async
from django.contrib.auth.models import User
from django.db import connection, connections
from django.db.utils import OperationalError
from openapi_spec_validator import validate

from django_bolt import BoltAPI, concurrency
from django_bolt.health import (
    HealthCheck,
    _health_check,
    add_health_check,
    check_database,
    health_handler,
    ready_handler,
    register_health_checks,
)
from django_bolt.openapi import OpenAPIConfig
from django_bolt.testing import TestClient
from tests.thread_pools import shutdown_closing_connections


@pytest.fixture(autouse=True)
def restore_global_checks():
    """Give each test the global list of checks as it is at import, and restore it after the test."""
    saved = _health_check._checks[:]
    yield
    _health_check._checks[:] = saved


class TestHealthCheck:
    """Test HealthCheck class."""

    def test_health_check_initialization(self):
        """Test HealthCheck initialization."""
        hc = HealthCheck()
        assert hc._checks == []

    def test_add_check(self):
        """Test adding custom health checks."""
        hc = HealthCheck()

        async def custom_check():
            return True, "OK"

        hc.add_check(custom_check)
        assert len(hc._checks) == 1
        assert hc._checks[0] == custom_check

    @pytest.mark.asyncio
    async def test_run_checks_all_healthy(self):
        """Test run_checks when all checks pass."""
        hc = HealthCheck()

        async def check1():
            return True, "Check 1 OK"

        async def check2():
            return True, "Check 2 OK"

        hc.add_check(check1)
        hc.add_check(check2)

        results = await hc.run_checks()
        assert results["status"] == "healthy"
        assert "check1" in results["checks"]
        assert "check2" in results["checks"]
        assert results["checks"]["check1"]["healthy"] is True
        assert results["checks"]["check2"]["healthy"] is True
        assert results["checks"]["check1"]["message"] == "Check 1 OK"
        assert results["checks"]["check2"]["message"] == "Check 2 OK"

    @pytest.mark.asyncio
    async def test_run_checks_one_unhealthy(self):
        """Test run_checks when one check fails."""
        hc = HealthCheck()

        async def check1():
            return True, "Check 1 OK"

        async def check2():
            return False, "Check 2 failed"

        hc.add_check(check1)
        hc.add_check(check2)

        results = await hc.run_checks()
        assert results["status"] == "unhealthy"
        assert results["checks"]["check1"]["healthy"] is True
        assert results["checks"]["check2"]["healthy"] is False
        assert "failed" in results["checks"]["check2"]["message"]

    @pytest.mark.asyncio
    async def test_run_checks_exception_handling(self):
        """Test run_checks handles exceptions in checks."""
        hc = HealthCheck()

        async def failing_check():
            raise RuntimeError("Check crashed")

        hc.add_check(failing_check)

        results = await hc.run_checks()
        assert results["status"] == "unhealthy"
        assert results["checks"]["failing_check"]["healthy"] is False
        assert "Check crashed" in results["checks"]["failing_check"]["message"]


class TestDatabaseCheck:
    """Test database health check."""

    @pytest.mark.asyncio
    @pytest.mark.django_db(transaction=True)
    async def test_check_database_success(self):
        """With database access, the check connects and reports success.

        The check runs on another thread. It must use the connection of that
        thread, not open the connection of the calling thread from there.
        """
        before = connection.connection
        try:
            assert await check_database() == (True, "Database connection OK")
            assert connection.connection is before
        finally:
            # The check connects on the thread of sync_to_async. Close it there:
            # resolve `connection` on that thread, not on this one.
            await sync_to_async(lambda: connection.close())()

    @pytest.mark.asyncio
    @pytest.mark.django_db(transaction=True)
    async def test_check_database_sees_a_database_that_went_away(self, monkeypatch):
        """Each check connects, so the second check sees the lost database.

        ensure_connection does nothing for an open connection. A check that
        kept its connection open reported success after the database went away.
        """
        assert await check_database() == (True, "Database connection OK")

        def refuse(*args, **kwargs):
            raise OperationalError("the database went away")

        monkeypatch.setattr(type(connections["default"]), "get_new_connection", refuse)

        assert await check_database() == (False, "Database error: the database went away")

    @pytest.mark.asyncio
    @pytest.mark.django_db(transaction=True)
    async def test_check_database_keeps_the_connection_of_its_thread(self, monkeypatch):
        """The check must not close a connection that a query still reads from.

        With one ORM thread, the check runs on the thread of the iterator. A
        check that closed the connection of that thread broke the next chunk.
        """
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=1, initializer=concurrency._mark_orm_thread)
        monkeypatch.setattr(concurrency, "_orm_executor", pool)
        try:
            await User.objects.abulk_create([User(username=f"user{index}") for index in range(7)])
            rows = User.objects.order_by("pk").values_list("username", flat=True).aiterator(chunk_size=3)
            first = [await anext(rows) for _ in range(3)]

            assert await check_database() == (True, "Database connection OK")

            rest = [username async for username in rows]
            assert first + rest == [f"user{index}" for index in range(7)]
        finally:
            shutdown_closing_connections(pool)

    @pytest.mark.asyncio
    async def test_check_database_handles_error(self):
        """A connection error gives (False, message), not an exception.

        Without the django_db mark, pytest-django blocks database access, so
        the connection attempt fails.
        """
        healthy, message = await check_database()
        assert healthy is False
        assert message.startswith("Database error:")


class TestHealthHandlers:
    """Test health endpoint handlers."""

    @pytest.mark.asyncio
    async def test_health_handler(self):
        """Test basic health endpoint."""
        result = await health_handler()
        assert isinstance(result, dict)
        assert result["status"] == "ok"

    @pytest.mark.asyncio
    @pytest.mark.django_db(transaction=True)
    async def test_ready_handler(self):
        """With all checks healthy, the handler gives the plain dict."""
        result = await ready_handler()
        assert isinstance(result, dict)
        assert result["status"] == "healthy"
        assert result["checks"]["check_database"]["healthy"] is True


class TestHealthIntegration:
    """Integration tests for health checks."""

    def test_register_health_checks(self):
        """Test registering health checks on API."""
        api = BoltAPI()
        initial_route_count = len(api._routes)

        register_health_checks(api)

        # Check that routes were registered (should have 2 more routes)
        assert len(api._routes) == initial_route_count + 2

        # Check handler names contain health/ready
        handlers = [route[3] for route in api._routes[initial_route_count:]]
        handler_names = [h.__name__ for h in handlers]
        assert "health_handler" in handler_names
        assert "ready_handler" in handler_names

    @pytest.mark.django_db(transaction=True)
    def test_registered_routes_answer_on_health_and_ready_paths(self):
        """Test that the registered endpoints answer on /health and /ready."""
        api = BoltAPI()
        register_health_checks(api)

        with TestClient(api) as client:
            health = client.get("/health")
            ready = client.get("/ready")

        assert health.status_code == 200
        assert health.json() == {"status": "ok"}
        assert ready.status_code == 200
        assert ready.json()["status"] == "healthy"
        assert "checks" in ready.json()

    def test_add_health_check_global(self):
        """Test adding global health check."""

        async def custom_check():
            return True, "Custom check OK"

        add_health_check(custom_check)

        # Check should be added to global instance
        assert custom_check in _health_check._checks

        # Clean up
        _health_check._checks.remove(custom_check)

    @pytest.mark.asyncio
    async def test_custom_health_check_integration(self):
        """Test custom health check integration."""
        # Clear existing checks
        original_checks = _health_check._checks.copy()
        _health_check._checks.clear()

        # Add custom check
        async def redis_check():
            # Simulate Redis check
            return True, "Redis OK"

        add_health_check(redis_check)

        # Run ready handler
        result = await ready_handler()
        assert result["status"] == "healthy"
        assert "redis_check" in result["checks"]
        assert result["checks"]["redis_check"]["healthy"] is True

        # Restore original checks
        _health_check._checks = original_checks


class TestReadyEndpoint:
    """The /ready endpoint through HTTP (#911)."""

    def test_string_enum_message_is_preserved(self):
        class Message(str, Enum):  # noqa: UP042 - Test the legacy string enum behavior.
            OK = "ok"

        async def custom():
            return 1, Message.OK

        checks = HealthCheck()
        checks.add_check(custom)
        result = asyncio.run(checks.run_checks())
        assert result["checks"]["custom"]["healthy"] is True
        assert result["checks"]["custom"]["message"] is Message.OK

        _health_check._checks.clear()
        add_health_check(custom)
        api = BoltAPI()
        register_health_checks(api)
        with TestClient(api) as client:
            response = client.get("/ready")
        assert response.status_code == 200
        assert response.json()["checks"]["custom"] == {"healthy": True, "message": "ok"}

    @pytest.mark.parametrize(
        ("value", "status_code", "status", "expected"),
        [
            ((True, "ok"), 200, "healthy", {"healthy": True, "message": "ok"}),
            ((1, "ok"), 200, "healthy", {"healthy": True, "message": "ok"}),
            ((True, None), 200, "healthy", {"healthy": True, "message": "None"}),
            ((True, 12), 200, "healthy", {"healthy": True, "message": "12"}),
            ((True, {"ms": 3}), 200, "healthy", {"healthy": True, "message": "{'ms': 3}"}),
            ((0, None), 503, "unhealthy", {"healthy": False, "message": "None"}),
        ],
    )
    def test_ready_normalizes_custom_check_results(self, value, status_code, status, expected):
        """The endpoint returns the declared types for custom check results."""
        _health_check._checks.clear()

        async def custom():
            return value

        add_health_check(custom)
        api = BoltAPI()
        register_health_checks(api)
        with TestClient(api) as client:
            response = client.get("/ready")

        assert response.status_code == status_code
        assert response.json() == {"status": status, "checks": {"custom": expected}}

    def test_ready_returns_503_when_a_check_fails(self):
        """A load balancer reads only the status code, so a failed check must give 503."""
        api = BoltAPI()
        register_health_checks(api)

        async def failing():
            return False, "cache down"

        add_health_check(failing)

        with TestClient(api) as client:
            response = client.get("/ready")

        assert response.status_code == 503
        body = response.json()
        assert body["status"] == "unhealthy"
        assert body["checks"]["failing"] == {"healthy": False, "message": "cache down"}

    def test_ready_returns_503_when_a_check_raises(self):
        """A check that raises counts as a failed check."""
        api = BoltAPI()
        register_health_checks(api)

        async def crashing():
            raise RuntimeError("boom")

        add_health_check(crashing)

        with TestClient(api) as client:
            response = client.get("/ready")

        assert response.status_code == 503
        assert response.json()["checks"]["crashing"] == {"healthy": False, "message": "Check failed: boom"}

    @pytest.mark.django_db(transaction=True)
    def test_ready_keeps_the_database_check_after_add_health_check(self):
        """A custom check added before the first request does not remove the database check."""
        api = BoltAPI()
        register_health_checks(api)

        async def cache():
            return True, "cache OK"

        add_health_check(cache)

        with TestClient(api) as client:
            response = client.get("/ready")

        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "healthy"
        assert body["checks"] == {
            "check_database": {"healthy": True, "message": "Database connection OK"},
            "cache": {"healthy": True, "message": "cache OK"},
        }

    @pytest.mark.django_db(transaction=True)
    def test_ready_gives_the_same_checks_when_it_runs_before_add_health_check(self):
        """The order of the first request and add_health_check() does not change the checks."""
        api = BoltAPI()
        register_health_checks(api)

        async def cache():
            return True, "cache OK"

        with TestClient(api) as client:
            first = client.get("/ready")
            add_health_check(cache)
            second = client.get("/ready")

        assert first.status_code == 200
        assert list(first.json()["checks"]) == ["check_database"]
        assert second.status_code == 200
        assert list(second.json()["checks"]) == ["check_database", "cache"]


class TestHealthCheckScenarios:
    """Test real-world health check scenarios."""

    @pytest.mark.asyncio
    async def test_multiple_services_all_healthy(self):
        """Test health check with multiple healthy services."""
        hc = HealthCheck()

        async def check_database():
            return True, "Database OK"

        async def check_redis():
            return True, "Redis OK"

        async def check_queue():
            return True, "Queue OK"

        hc.add_check(check_database)
        hc.add_check(check_redis)
        hc.add_check(check_queue)

        results = await hc.run_checks()
        assert results["status"] == "healthy"
        assert len(results["checks"]) == 3

    @pytest.mark.asyncio
    async def test_multiple_services_one_degraded(self):
        """Test health check with one degraded service."""
        hc = HealthCheck()

        async def check_database():
            return True, "Database OK"

        async def check_redis():
            return False, "Redis connection timeout"

        async def check_queue():
            return True, "Queue OK"

        hc.add_check(check_database)
        hc.add_check(check_redis)
        hc.add_check(check_queue)

        results = await hc.run_checks()
        assert results["status"] == "unhealthy"
        assert results["checks"]["check_database"]["healthy"] is True
        assert results["checks"]["check_redis"]["healthy"] is False
        assert results["checks"]["check_queue"]["healthy"] is True

    @pytest.mark.asyncio
    async def test_async_check_performance(self):
        """Test that async checks run concurrently."""
        hc = HealthCheck()
        start_time = time.time()

        async def slow_check1():
            await asyncio.sleep(0.1)
            return True, "Check 1 OK"

        async def slow_check2():
            await asyncio.sleep(0.1)
            return True, "Check 2 OK"

        hc.add_check(slow_check1)
        hc.add_check(slow_check2)

        await hc.run_checks()
        elapsed = time.time() - start_time

        # Two 0.1s checks running concurrently should complete in ~0.1s
        assert elapsed < 0.15


def _resolve_schema(spec, schema):
    while "$ref" in schema:
        name = schema["$ref"].rsplit("/", 1)[1]
        schema = spec["components"]["schemas"][name]
    return schema


class TestHealthOpenAPI:
    """Test the OpenAPI schemas of the health endpoints."""

    def test_health_and_ready_response_schemas(self):
        api = BoltAPI(openapi_config=OpenAPIConfig(title="Health", version="1"))
        register_health_checks(api)
        with TestClient(api) as client:
            response = client.get("/docs/openapi.json")
        assert response.status_code == 200
        spec = response.json()
        validate(spec)
        response = spec["paths"]["/health"]["get"]["responses"]["200"]
        schema = _resolve_schema(spec, response["content"]["application/json"]["schema"])

        assert set(schema["properties"]) == {"status"}
        assert schema["properties"]["status"]["enum"] == ["ok"]

        components = spec["components"]["schemas"]
        assert "HealthEndpointResponse" in components
        assert "HealthCheckResult" in components
        responses = spec["paths"]["/ready"]["get"]["responses"]
        for code, status, name in (
            ("200", "healthy", "HealthyReadinessResponse"),
            ("503", "unhealthy", "UnhealthyReadinessResponse"),
        ):
            assert name in components
            schema = _resolve_schema(spec, responses[code]["content"]["application/json"]["schema"])
            assert set(schema["properties"]) == {"status", "checks"}
            assert schema["properties"]["status"]["enum"] == [status]
            checks = _resolve_schema(spec, schema["properties"]["checks"])
            check = _resolve_schema(spec, checks["additionalProperties"])
            assert set(check["properties"]) == {"healthy", "message"}
            assert check["properties"]["healthy"]["type"] == "boolean"
            assert check["properties"]["message"]["type"] == "string"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
