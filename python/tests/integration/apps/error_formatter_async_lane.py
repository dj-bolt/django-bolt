"""Async error formatter app with a sync Django middleware: the sync routes run on request lanes."""

from __future__ import annotations

import asyncio
import threading

from django_bolt import BoltAPI
from django_bolt.auth import IsAuthenticated
from django_bolt.error_handlers import BoltError
from django_bolt.exceptions import HTTPException
from django_bolt.middleware import DjangoMiddleware
from django_bolt.responses import JSON

_tenant = threading.local()


class TenantMiddleware:
    """Keep the tenant in a thread-local, as django-tenants does."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        _tenant.name = "acme"
        response = self.get_response(request)
        response["X-Tenant"] = getattr(_tenant, "name", "lost")
        response["X-Status-Seen"] = str(response.status_code)
        _tenant.name = None
        return response


async def formatter(error: BoltError, request) -> JSON:
    await asyncio.sleep(0.001)
    return JSON({"kind": error.kind, "path": request.path}, status_code=error.status)


api = BoltAPI(error_formatter=formatter, middleware=[DjangoMiddleware(TenantMiddleware)])


@api.get("/health")
def health():
    return {"status": "ok"}


@api.get("/private", guards=[IsAuthenticated()])
def private() -> dict:
    return {}


@api.get("/conflict")
def conflict() -> dict:
    raise HTTPException(409, "Already exists")
