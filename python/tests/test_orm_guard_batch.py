"""Check live Django hooks without a trip through Python for every SQL predicate."""

from __future__ import annotations

import sys

import pytest
from django.db.models import Q, lookups

from django_bolt import _core, _orm_schema
from tests.test_models import Tag


def _guard_calls(validate, keys):
    calls = []

    def observe(frame, event, fn):
        if event == "c_call" and type(fn.__self__).__module__ == _core.__name__:
            calls.append(fn.__qualname__)

    previous = sys.getprofile()
    sys.setprofile(observe)
    try:
        assert validate(keys)
    finally:
        sys.setprofile(previous)
    return calls


@pytest.mark.parametrize("stage", ["can_filter", "accepts"])
def test_batch_checks_each_lookup_and_reloads_the_registry(monkeypatch, stage):
    schema = _orm_schema.schema_for(Tag)
    validate = getattr(schema, stage)
    condition = Q(pk__gte=1) & (Q(name__icontains="a") | Q(description="x"))
    plan = schema.plan.filter(Q, (condition,), {"pk__in": [1, 2]}, False)
    keys = plan.lookups()
    assert len(keys) == 4
    calls = _guard_calls(validate, keys)
    assert len(calls) == 1, calls

    field = Tag._meta.get_field("name")
    with monkeypatch.context() as patch:
        patch.setitem(field.get_lookups(), "icontains", lookups.Contains)
        assert not validate(keys)
        assert validate(tuple(key for key in keys if key[1] != "icontains"))
    assert validate(keys)
    with monkeypatch.context() as patch:
        patch.setattr(field, "instance_lookups", {"icontains": lookups.Contains}, raising=False)
        assert not validate(keys)
    assert validate(keys)

    class CustomRegistry:
        def __get__(self, obj, owner):
            raise AssertionError("The guard bound an application descriptor.")

    with monkeypatch.context() as patch:
        patch.setattr(type(field), "class_lookups", CustomRegistry(), raising=False)
        assert not validate(keys)
    assert validate(keys)
