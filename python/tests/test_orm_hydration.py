"""Check the live state and decoded values of native model batches."""

from __future__ import annotations

import gc
from decimal import Decimal

import pytest
from django.db import models
from django.db.models import base
from django.db.models.query_utils import DeferredAttribute

from django_bolt import _orm_expressions, _orm_rows


class Owner(models.Model):
    name = models.TextField()

    class Meta:
        app_label = "orm_hydration"


class Entry(models.Model):
    owner = models.ForeignKey(Owner, models.CASCADE, null=True)

    class Meta:
        app_label = "orm_hydration"


OWNER = ("id", "name")
ENTRY = ("id", "owner_id")
JOIN = ((0, Entry._meta.get_field("owner"), OWNER),)


def test_plain_storage_matches_django_before_accessing_the_instance_dictionary():
    queryset = Owner.objects.all()
    rows = [(1, "a")]
    options = {"fetch_mode": models.FETCH_ONE} if hasattr(models, "FETCH_ONE") else {}
    expected = Owner.from_db("replica", OWNER, rows[0], **options)
    (actual,) = _orm_rows.native_rows(queryset, OWNER, rows, "replica", defer_hooks=True)
    # Some interpreters keep attributes inline until the first access to __dict__.
    expected_dicts = sum(type(item) is dict for item in gc.get_referents(expected))
    assert sum(type(item) is dict for item in gc.get_referents(actual)) == expected_dicts
    assert vars(actual._state) == vars(expected._state)
    assert actual.pk == expected.pk and actual.name == expected.name


def test_late_data_descriptor_cannot_run_during_scalar_assignment(monkeypatch):
    queryset = Owner.objects.all()
    assert _orm_rows.native_supported(queryset, OWNER)
    monkeypatch.setattr(DeferredAttribute, "__delete__", object(), raising=False)
    assert not _orm_rows.native_supported(queryset, OWNER)
    assert _orm_rows.native_rows(queryset, OWNER, [(1, "a")], "replica", defer_hooks=True) is None


def test_numeric_annotations_reuse_exact_driver_tuples():
    names = ("rank", "name")
    values = Owner.objects.annotate(rank=models.F("id") + 1).values_list(*names)
    shape = _orm_expressions.AnnotationRows(names, ((0, "int"),), OWNER, (), None)
    rows = [(1, "a"), (None, "b")]
    result = _orm_rows.native_rows(values, shape, rows, "replica")
    assert result is rows
    assert all(got is row for got, row in zip(result, rows, strict=True))


def test_numeric_annotations_copy_only_changed_rows_and_preserve_the_driver_result():
    names = ("rank", "mean")
    values = Owner.objects.annotate(rank=models.F("id") + 1, mean=models.Avg("id")).values_list(*names)
    shape = _orm_expressions.AnnotationRows(names, ((0, "int"), (1, "float")), OWNER, (), None)
    rows = [(1, 2.0), (True, 5), (None, Decimal("1.25")), (None, None)]
    result = _orm_rows.native_rows(values, shape, rows, "replica")
    assert result is not rows
    assert result[0] is rows[0] and result[3] is rows[3]
    assert result[1] == (1, 5.0) and result[2] == (None, 1.25)
    assert type(result[1][0]) is int and type(result[1][1]) is float and type(result[2][1]) is float
    assert rows[1][0] is True and type(rows[1][1]) is int and type(rows[2][1]) is Decimal


@pytest.mark.parametrize(
    "member", ["__init__", "__setattr__", "db"] + (["fetch_mode"] if hasattr(models, "FETCH_ONE") else [])
)
def test_state_overrides_installed_while_the_query_runs_defer_to_django(monkeypatch, member):
    queryset = Owner.objects.all()
    assert _orm_rows.native_supported(queryset, OWNER)

    def unexpected(*args, **kwargs):
        raise AssertionError("The guard bound or called a state hook.")

    hook = property(unexpected, unexpected) if member in ("db", "fetch_mode") else unexpected
    monkeypatch.setattr(base.ModelState, member, hook)
    assert not _orm_rows.native_supported(queryset, OWNER)
    assert _orm_rows.native_rows(queryset, OWNER, [(1, "a")], "replica", defer_hooks=True) is None


def test_late_relation_cache_descriptor_runs_only_in_django(monkeypatch):
    queryset = Entry.objects.all()
    shape = _orm_rows.related_shape(queryset, ENTRY, JOIN)
    assert shape is not None
    descriptor = base.ModelStateFieldsCacheDescriptor
    original = descriptor.__get__
    seen = []

    def cached(self, instance, cls=None):
        seen.append(instance)
        return original(self, instance, cls)

    rows = [(3, 1, 1, "a")]
    with monkeypatch.context() as patch:
        patch.setattr(descriptor, "__get__", cached)
        assert _orm_rows.related_shape(queryset, ENTRY, JOIN) is None
        assert _orm_rows.native_rows(queryset, shape, rows, "replica", defer_hooks=True) is None
        assert not seen
        (entry,) = _orm_rows.native_rows(queryset, shape, rows, "replica")
        assert entry.owner.pk == 1 and entry._state in seen
    assert _orm_rows.related_shape(queryset, ENTRY, JOIN) is not None
