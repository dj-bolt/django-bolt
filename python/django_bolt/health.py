"""Health check endpoints for Django-Bolt.

Provides standard health check endpoints for monitoring and load balancers.
"""

import asyncio
from collections.abc import Callable
from typing import Literal, TypedDict

from asgiref.sync import sync_to_async
from django.db import DEFAULT_DB_ALIAS, DatabaseError, connections

from .responses import JSON


class HealthEndpointResponse(TypedDict):
    """Response body of the liveness endpoint."""

    status: Literal["ok"]


class HealthCheckResult(TypedDict):
    """Result of one readiness check."""

    healthy: bool
    message: str


class HealthyReadinessResponse(TypedDict):
    """Response body when all readiness checks pass."""

    status: Literal["healthy"]
    checks: dict[str, HealthCheckResult]


class UnhealthyReadinessResponse(TypedDict):
    """Response body when a readiness check fails."""

    status: Literal["unhealthy"]
    checks: dict[str, HealthCheckResult]


ReadinessResponse = HealthyReadinessResponse | UnhealthyReadinessResponse


class HealthCheck:
    """Health check configuration and helpers."""

    def __init__(self):
        self._checks: list[Callable] = []

    def add_check(self, check_func: Callable) -> None:
        """Add a custom health check.

        Args:
            check_func: Async function that returns (bool, str) - (is_healthy, message)
        """
        self._checks.append(check_func)

    async def run_checks(self) -> ReadinessResponse:
        """Run all configured health checks.

        Returns:
            Dictionary with health check results
        """
        return (await self._run())[1]

    async def _run(self) -> tuple[bool, ReadinessResponse]:
        # Give the aggregate result as a bool too, so a caller does not compare strings.
        results_list = await asyncio.gather(
            *(check() for check in self._checks),
            return_exceptions=True,
        )

        results: dict[str, HealthCheckResult] = {}
        all_healthy = True

        for check, result in zip(self._checks, results_list, strict=True):
            if isinstance(result, Exception):
                results[check.__name__] = {
                    "healthy": False,
                    "message": f"Check failed: {result!s}",
                }
                all_healthy = False
            else:
                is_healthy, message = result
                is_healthy = bool(is_healthy)
                results[check.__name__] = {
                    "healthy": is_healthy,
                    "message": message if isinstance(message, str) else str(message),
                }
                if not is_healthy:
                    all_healthy = False

        if all_healthy:
            return True, {"status": "healthy", "checks": results}
        return False, {"status": "unhealthy", "checks": results}


def _ensure_connection() -> None:
    # Connect with a new connection, then close it. ensure_connection does
    # nothing for an open connection, so each check must connect again to see
    # a lost database. The check must not close the connection of its thread:
    # a query on that thread can still read from it.
    probe = connections.create_connection(DEFAULT_DB_ALIAS)
    try:
        probe.ensure_connection()
        if not probe.is_usable():
            raise DatabaseError("database connection is not usable")
    finally:
        probe.close()


async def check_database() -> tuple[bool, str]:
    """Check database connectivity.

    Returns:
        Tuple of (is_healthy, message)
    """
    try:
        await sync_to_async(_ensure_connection)()

        return True, "Database connection OK"
    except Exception as e:
        return False, f"Database error: {e!s}"


# Global health check instance. The database check is in the list from the
# start, so add_health_check() and the first request do not change it.
_health_check = HealthCheck()
_health_check.add_check(check_database)


# Health endpoint handlers


async def health_handler() -> HealthEndpointResponse:
    """Simple liveness check.

    Returns:
        Dictionary with status
    """
    return {"status": "ok"}


async def ready_handler() -> ReadinessResponse | JSON:
    """Readiness check with dependency checks.

    A readiness probe reads only the status code. Thus a failed check gives
    status 503 with the same body.

    Returns:
        Dictionary with readiness status and checks, or a 503 response
    """
    healthy, results = await _health_check._run()
    if healthy:
        return results
    return JSON(results, status_code=503)


def register_health_checks(api) -> None:
    """Register health check endpoints on a BoltAPI instance.

    Args:
        api: BoltAPI instance
    """
    api.get("/health")(health_handler)
    api.get("/ready", response_model={200: HealthyReadinessResponse, 503: UnhealthyReadinessResponse})(ready_handler)


def add_health_check(check_func: Callable) -> None:
    """Add a custom health check.

    Args:
        check_func: Async function that returns (bool, str)

    Example:
        ```python
        from django_bolt.health import add_health_check

        async def check_redis():
            # Check redis connection
            return True, "Redis OK"

        add_health_check(check_redis)
        ```
    """
    _health_check.add_check(check_func)
