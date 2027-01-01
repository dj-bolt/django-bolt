"""PostgreSQL applies a time zone even to a date-to-date or time-to-time cast."""

from __future__ import annotations

from datetime import timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo

import pytest
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models.functions import TruncDate, TruncTime
from django.test import override_settings
from django.utils.timezone import override

from django_bolt import _orm_native, _orm_resolved

from .test_orm_temporal import Event


@pytest.mark.parametrize("cast,source", [(TruncDate, "day"), (TruncTime, "start")])
@pytest.mark.parametrize("explicit", [None, ZoneInfo("Europe/Paris"), timezone(timedelta(hours=3))])
@pytest.mark.parametrize("use_tz", [True, False])
def test_temporal_cast_keeps_source_and_result_zones(monkeypatch, cast, source, explicit, use_tz):
    monkeypatch.setattr(_orm_native, "enabled", True)
    db = DatabaseWrapper({"OPTIONS": {}})
    query = Event.objects.values(
        local=cast(source, tzinfo=explicit),
        nested=cast(cast("stamp", tzinfo=ZoneInfo("Asia/Tokyo")), tzinfo=explicit),
    ).query
    with override_settings(USE_TZ=use_tz), override("America/New_York"):
        actual = _orm_resolved.compile_statement(query.clone().get_compiler(connection=db))
        expected = query.clone().get_compiler(connection=db).as_sql()
    assert actual == expected
    assert db.connection is None


@pytest.mark.parametrize("expression", [TruncDate("day"), TruncTime("start")])
@override_settings(USE_TZ=True)
def test_same_type_cast_preserves_custom_timezone_hook(monkeypatch, expression):
    class CustomZone(tzinfo):
        def tzname(self, value):
            raise AssertionError("Custom timezone called during native compilation.")

    monkeypatch.setattr(_orm_native, "enabled", True)
    db = DatabaseWrapper({"OPTIONS": {}})
    query = Event.objects.values(local=expression).query
    with override(CustomZone()):
        assert _orm_resolved.compile_statement(query.get_compiler(connection=db)) is None
