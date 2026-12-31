"""Health check endpoints for Django-Bolt.

Provides standard health check endpoints for monitoring and load balancers.
"""

import asyncio
import logging
from collections.abc import Callable
from typing import Any

from asgiref.sync import sync_to_async
from django.conf import settings
from django.db import DEFAULT_DB_ALIAS, DatabaseError, connections

from .responses import JSON

logger = logging.getLogger(__name__)


def _failure_message(check_name: str, message: str, exc: Exception) -> str:
    """Log the exception of a check. Give its text to the client only with DEBUG=True.

    A readiness route is often public, and the text can contain a database host or a user name.
    """
    logger.warning("Health check %r failed", check_name, exc_info=exc)
    return f"{message}: {exc!s}" if settings.configured and settings.DEBUG else message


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

    async def run_checks(self) -> dict[str, Any]:
        """Run all configured health checks.

        Returns:
            Dictionary with health check results
        """
        return (await self._run())[1]

    async def _run(self) -> tuple[bool, dict[str, Any]]:
        # Give the aggregate result as a bool too, so a caller does not compare strings.
        results_list = await asyncio.gather(
            *(check() for check in self._checks),
            return_exceptions=True,
        )

        results = {}
        all_healthy = True

        for check, result in zip(self._checks, results_list, strict=True):
            if isinstance(result, Exception):
                results[check.__name__] = {
                    "healthy": False,
                    "message": _failure_message(check.__name__, "Check failed", result),
                }
                all_healthy = False
            else:
                is_healthy, message = result
                results[check.__name__] = {
                    "healthy": is_healthy,
                    "message": message,
                }
                if not is_healthy:
                    all_healthy = False

        return all_healthy, {
            "status": "healthy" if all_healthy else "unhealthy",
            "checks": results,
        }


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
        return False, _failure_message("check_database", "Database error", e)


# Global health check instance. The database check is in the list from the
# start, so add_health_check() and the first request do not change it.
_health_check = HealthCheck()
_health_check.add_check(check_database)


# Health endpoint handlers


async def health_handler() -> dict[str, str]:
    """Simple liveness check.

    Returns:
        Dictionary with status
    """
    return {"status": "ok"}


async def ready_handler() -> dict[str, Any]:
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
    api.get("/ready")(ready_handler)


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
