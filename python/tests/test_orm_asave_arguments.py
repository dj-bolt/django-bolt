"""Preserve positional asave reporting at the caller across the Django 6.0 change."""

from __future__ import annotations

import warnings

import django
import pytest
from django.db import models
from django.test.utils import isolate_apps

from django_bolt import _orm_save


@pytest.mark.asyncio
async def test_asave_positional_arguments_match_django_and_warn_at_the_caller():
    saved = []
    with isolate_apps():

        class Entry(models.Model):
            def save(self, **kwargs):
                saved.append(kwargs)

            class Meta:
                app_label = "tests"

        row = Entry()
        for save in (_orm_save._asave, _orm_save.asave):
            with warnings.catch_warnings(record=True) as seen:
                warnings.simplefilter("always")
                if django.VERSION >= (6, 0):
                    with pytest.raises(TypeError):
                        await save(row, True)
                    assert seen == [] and saved == []
                    continue
                await save(row, False, True, "other", [])
                assert saved.pop() == {
                    "force_insert": False,
                    "force_update": True,
                    "using": "other",
                    "update_fields": [],
                }
                with pytest.raises(TypeError, match="multiple values for argument 'force_insert'"):
                    await save(row, False, force_insert=True)
                with pytest.raises(TypeError, match="takes from 1 to 5 positional arguments"):
                    await save(row, True, False, None, None, 1)
                assert [warning.filename for warning in seen] == [__file__] * 3
                assert all(str(w.message) == "Passing positional arguments to asave() is deprecated" for w in seen)
                assert saved == []
