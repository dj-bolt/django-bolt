"""Check the live state and decoded values of native model batches."""

from __future__ import annotations

import gc
from decimal import Decimal

import pytest
from django.db import models
from django.db.models import base
from django.db.models.query_utils import DeferredAttribute

from django_bolt import _core, _orm_expressions, _orm_rows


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


def test_numeric_dictionary_projection_casts_during_construction(monkeypatch):
    names = ("rank", "name", "mean")
    values = Owner.objects.annotate(rank=models.F("id") + 1, mean=models.Avg("id")).values(*names)
    shape = _orm_expressions.AnnotationRows(names, ((0, "int"), (2, "float")), OWNER, (), None)
    rows = [(True, "a", Decimal("1.5")), (2, "b", 2.5), (None, "c", None)]

    def unexpected(*args):
        raise AssertionError("A dictionary projection built an intermediate batch of tuples.")

    monkeypatch.setattr(_core, "_orm_cast_rows", unexpected)
    result = _orm_rows.native_rows(values, shape, rows, "replica")
    assert result == [
        {"rank": 1, "name": "a", "mean": 1.5},
        {"rank": 2, "name": "b", "mean": 2.5},
        {"rank": None, "name": "c", "mean": None},
    ]
    assert all(tuple(row) == names for row in result)
    assert type(result[0]["rank"]) is int and type(result[0]["mean"]) is float
    assert rows[0][0] is True and type(rows[0][2]) is Decimal


def test_numeric_dictionary_projection_checks_columns():
    names = ("rank", "rank")
    assert _core._orm_dict_rows(names, [(3.5, 4)], ((0, int),)) == [{"rank": 4}]
    for casts in (((2, float),), ((1, float), (0, int))):
        with pytest.raises(ValueError, match="column"):
            _core._orm_dict_rows(names, [(3, 4)], casts)


def test_annotation_keeps_the_planned_named_row_type():
    names = ("rank", "name")
    values = Owner.objects.annotate(rank=models.F("id") + 1).values_list(*names, named=True)
    row_type = _orm_rows.native_shape(values, names)
    shape = _orm_expressions.AnnotationRows(row_type, ((0, "int"),), OWNER, (), None)
    values._iterable_class = models.query.ValuesListIterable
    (row,) = _orm_rows.native_rows(values, shape, [(True, "a")], "replica")
    assert type(row) is row_type and row.rank == 1 and type(row.rank) is int and row.name == "a"


@pytest.mark.parametrize("casts", [None, ((0, float),)])
@pytest.mark.parametrize("count", [1, 2, 6])
def test_dictionary_batch_allocates_only_the_requested_list_slots(casts, count):
    rows = [(1, "a")] * count
    result = _core._orm_dict_rows(OWNER, rows, casts)
    assert result == [{"id": 1, "name": "a"}] * count
    assert all(type(item["id"]) is (float if casts else int) for item in result)
    # Compare against the input list on this interpreter, independent of pointer size.
    assert result.__sizeof__() == rows.__sizeof__()
    assert len({id(item) for item in result}) == count


@pytest.mark.parametrize("prefix", [[], [(1, "a"), (2, "b")], [(1, "a")] * 6])
@pytest.mark.parametrize("casts", [None, ((0, float),)])
def test_dictionary_checks_each_driver_row_before_using_it(prefix, casts):
    with pytest.raises(ValueError, match="number of columns"):
        _core._orm_dict_rows(OWNER, [*prefix, (3,)], casts)
    with pytest.raises(TypeError):
        _core._orm_dict_rows(OWNER, [*prefix, [3, "c"]], casts)
    if casts:
        with pytest.raises(ValueError, match="could not convert"):
            _core._orm_dict_rows(OWNER, [*prefix, ("bad", "c")], casts)


def test_converter_cannot_silently_truncate_the_result():
    rows = [(1,), (2,)]

    def remove_later(value, col, connection):
        rows.pop()
        return value

    with pytest.raises(IndexError):
        _core._orm_convert_rows(rows, [(0, remove_later, None)], None)


def test_materialized_model_batch_allocates_only_its_result_slots():
    rows = [(1, "a"), (2, "b")]
    result = _orm_rows.native_rows(Owner.objects.all(), OWNER, rows, "default", defer_hooks=True)
    assert [item.name for item in result] == ["a", "b"]
    assert result.__sizeof__() == rows.__sizeof__()
