"""Compare Bolt's row processing with Django for decoded PostgreSQL rows."""

from __future__ import annotations

import pickle
from contextlib import nullcontext
from functools import wraps
from importlib.util import module_from_spec, spec_from_file_location

import pytest
from django.db import models
from django.db.models import query
from django.db.models.fields.related_descriptors import ForeignKeyDeferredAttribute
from django.db.models.query import (
    FlatValuesListIterable,
    ModelIterable,
    NamedValuesListIterable,
    ValuesIterable,
    ValuesListIterable,
)
from django.db.models.query_utils import DeferredAttribute
from django.db.models.signals import post_init, pre_init
from django.test.utils import isolate_apps

from django_bolt import _orm_expressions, _orm_rows


class Reading(models.Model):
    label = models.CharField(max_length=50, null=True, db_column="Reading Label")
    active = models.BooleanField()

    class Meta:
        app_label = "orm_rows"


class Link(models.Model):
    source = models.ForeignKey(Reading, models.CASCADE)
    target = models.OneToOneField(Reading, models.CASCADE, related_name="+", null=True)

    class Meta:
        app_label = "orm_rows"


FIELDS = ("id", "label", "active")
ROWS = [(7, "λ", True), (8, None, False)]


def test_native_models_match_django_and_have_independent_state():
    queryset = Reading.objects.all()
    options = {}
    if hasattr(models, "FETCH_RAISE"):
        queryset = queryset.fetch_mode(models.FETCH_RAISE)
        options["fetch_mode"] = models.FETCH_RAISE
    assert _orm_rows.native_supported(queryset, FIELDS)
    objects = _orm_rows.native_rows(queryset, FIELDS, ROWS, "replica")
    assert len(objects) == len(ROWS)
    for obj, row in zip(objects, ROWS, strict=True):
        expected = Reading.from_db("replica", FIELDS, row, **options)
        assert type(obj) is Reading
        assert obj == expected
        assert vars(obj._state) == vars(expected._state)
        assert obj.get_deferred_fields() == set()
        assert [getattr(obj, field) for field in FIELDS] == list(row)
    objects[0]._state.fields_cache["test"] = 42
    assert not objects[1]._state.fields_cache
    assert _orm_rows.native_rows(queryset, FIELDS, [], "default") == []


@isolate_apps("tests")
def test_native_rows_recheck_hooks_on_each_abstract_base(monkeypatch):
    class Labelled(models.Model):
        label = models.TextField(null=True)

        class Meta:
            abstract = True
            app_label = "tests"

    class Active(models.Model):
        active = models.BooleanField()

        class Meta:
            abstract = True

    class Combined(Labelled, Active):
        pass

    queryset = Combined.objects.all()
    assert _orm_rows.native_supported(queryset, FIELDS)
    objects = _orm_rows.native_rows(queryset, FIELDS, ROWS, "replica", defer_hooks=True)
    assert [(obj.pk, obj.label, obj.active) for obj in objects] == ROWS
    assert all(type(obj) is Combined and obj._state.db == "replica" and not obj._state.adding for obj in objects)

    def init(*args, **kwargs):
        raise AssertionError("The row check called an inherited constructor.")

    class Descriptor:
        def __get__(self, obj, owner):
            raise AssertionError("The row check bound an inherited descriptor.")

    for base, name, hook in (
        (Labelled, "__init__", init),
        (Active, "from_db", Descriptor()),
        (Active, "_state", Descriptor()),
        (Active, "_meta", Descriptor()),
    ):
        with monkeypatch.context() as patch:
            patch.setattr(base, name, hook, raising=False)
            assert not _orm_rows.native_supported(queryset, FIELDS)
            assert _orm_rows.native_rows(queryset, FIELDS, ROWS, "replica", defer_hooks=True) is None
        assert _orm_rows.native_supported(queryset, FIELDS)


@isolate_apps("tests")
def test_only_abstract_model_bases_allow_native_rows():
    class AbstractReading(models.Model):
        label = models.TextField()

        class Meta:
            abstract = True
            app_label = "tests"

    class Concrete(AbstractReading):
        active = models.BooleanField()

    class Child(Concrete):
        pass

    class Proxy(Concrete):
        class Meta:
            app_label = "tests"
            proxy = True

    class Mixin:
        pass

    class Mixed(Mixin, AbstractReading):
        active = models.BooleanField()

    class TrailingMixin(AbstractReading, Mixin):
        active = models.BooleanField()

    assert _orm_rows.native_supported(Concrete.objects.all(), FIELDS)
    for model in (Child, Proxy, Mixed, TrailingMixin):
        names = tuple(field.attname for field in model._meta.concrete_fields)
        assert not _orm_rows.native_supported(model.objects.all(), names)


def test_native_projections_keep_column_order_and_nulls():
    names = ("label", "pk")
    rows = [("λ", 7), (None, 8), ("λ", 7)]
    values = Reading.objects.values(*names)
    tuples = Reading.objects.values_list(*names)
    flat = Reading.objects.values_list("label", flat=True)
    assert _orm_rows.native_supported(values, names)
    assert _orm_rows.native_supported(tuples, names)
    assert _orm_rows.native_supported(flat, ("label",))
    result = _orm_rows.native_rows(values, names, rows, "default")
    assert [tuple(row.items()) for row in result] == [tuple(zip(names, row, strict=True)) for row in rows]
    assert result[0] is not result[2]
    assert _orm_rows.native_rows(tuples, names, rows, "default") == rows
    assert _orm_rows.native_rows(flat, ("label",), [("λ",), (None,)], "default") == ["λ", None]


@pytest.mark.parametrize(
    ("fields", "rows"), [((), ROWS), (("label", "pk"), [("λ", 7), (None, 8)]), (("active",), [(True,), (False,)])]
)
def test_named_rows_use_djangos_cached_row_class(fields, rows):
    queryset = Reading.objects.values_list(*fields, named=True)
    names = fields or FIELDS
    assert _orm_rows.native_supported(queryset, names)
    shape = _orm_rows.native_shape(queryset, names)
    assert shape is query.create_namedtuple_class(*names)
    objects = _orm_rows.native_rows(queryset, shape, rows, "default")
    assert objects == rows
    for obj in objects:
        assert type(obj) is shape
        assert obj._fields == names
        assert obj._asdict() == dict(zip(names, obj, strict=True))
        assert type(pickle.loads(pickle.dumps(obj))) is shape
    assert _orm_rows.native_rows(queryset, shape, [], "default") == []


@pytest.mark.parametrize("owner", [NamedValuesListIterable, ValuesListIterable])
def test_named_iterator_and_its_parent_must_both_be_standard(monkeypatch, owner):
    queryset = Reading.objects.values_list("label", named=True)
    assert _orm_rows.native_supported(queryset, ("label",))
    monkeypatch.setattr(owner, "__iter__", lambda _self: iter(()))
    assert not _orm_rows.native_supported(queryset, ("label",))


def test_named_factory_hook_is_checked_without_calling_it(monkeypatch):
    queryset = Reading.objects.values_list("label", named=True)
    assert _orm_rows.native_supported(queryset, ("label",))
    shape = _orm_rows.native_shape(queryset, ("label",))

    def hook(*names):
        raise AssertionError("An existing iterator must keep its row class.")

    monkeypatch.setattr(query, "create_namedtuple_class", hook)
    assert not _orm_rows.native_supported(queryset, ("label",))
    result = _orm_rows.native_rows(queryset, shape, [("A",)], "default", defer_hooks=True)
    assert type(result[0]) is shape
    assert result[0].label == "A"


def test_relation_ids_match_django_without_loading_related_objects():
    queryset = Link.objects.all()
    names = ("id", "source_id", "target_id")
    rows = [(7, 1, 2), (8, 2, None)]
    assert _orm_rows.native_supported(queryset, names)
    objects = _orm_rows.native_rows(queryset, names, rows, "replica")
    for obj, row in zip(objects, rows, strict=True):
        assert (obj.pk, obj.source_id, obj.target_id) == row
        assert obj._state.db == "replica"
        assert not obj._state.fields_cache
    objects[0].target = Reading(id=10)
    assert objects[0]._state.fields_cache["target"].pk == 10
    objects[0].target_id = 11
    assert "target" not in objects[0]._state.fields_cache


def test_relation_cache_hook_stays_with_django(monkeypatch):
    queryset = Link.objects.all()
    names = ("id", "source_id", "target_id")

    def hook(*args, **kwargs):
        raise AssertionError("The eligibility check must not call hooks.")

    assert _orm_rows.native_supported(queryset, names)
    monkeypatch.setattr(Link._meta.get_field("source"), "is_cached", hook)
    assert not _orm_rows.native_supported(queryset, names)


def test_compiler_converters_and_deferred_values_survive_batch_hydration():
    queryset = Reading.objects.all()
    compiler = queryset.query.get_compiler("default")
    compiler.as_sql()
    rows = [(i, models.DEFERRED, i % 2) for i in range(12)]
    objects = _orm_rows.model_rows(queryset, compiler, rows, "default")
    converted = list(compiler.results_iter((rows,), tuple_expected=True))
    decoded = _orm_rows.native_rows(queryset, FIELDS, converted, "default")
    for batch in (objects, decoded):
        for obj, (pk, _, active) in zip(batch, rows, strict=True):
            assert obj.pk == pk
            assert obj.active is bool(active)
            assert obj.get_deferred_fields() == {"label"}


@pytest.mark.parametrize("signal", [pre_init, post_init])
def test_model_init_signals_are_checked_each_time(signal):
    queryset = Reading.objects.all()

    def receiver(**kwargs):
        raise AssertionError("The eligibility check must not send signals.")

    assert _orm_rows.native_supported(queryset, FIELDS)
    signal.connect(receiver, sender=Reading)
    try:
        assert not _orm_rows.native_supported(queryset, FIELDS)
        assert _orm_rows.native_supported(Reading.objects.values(*FIELDS), FIELDS)
    finally:
        signal.disconnect(receiver, sender=Reading)
    assert _orm_rows.native_supported(queryset, FIELDS)


def test_signal_connected_while_query_is_in_flight():
    queryset = Reading.objects.all()
    seen = []

    def receiver(instance, **kwargs):
        seen.append((instance.pk, instance._state.adding))

    assert _orm_rows.native_supported(queryset, FIELDS)
    post_init.connect(receiver, sender=Reading)
    try:
        assert _orm_rows.native_rows(queryset, FIELDS, ROWS, "replica", defer_hooks=True) is None
        assert seen == []
        objects = _orm_rows.native_rows(queryset, FIELDS, ROWS, "replica")
    finally:
        post_init.disconnect(receiver, sender=Reading)
    assert seen == [(7, True), (8, True)]
    assert all(obj._state.db == "replica" and not obj._state.adding for obj in objects)


@pytest.mark.parametrize("name", ["__init__", "from_db"])
def test_model_hook_installed_while_query_is_in_flight(monkeypatch, name):
    queryset = Reading.objects.all()
    assert _orm_rows.native_supported(queryset, FIELDS)
    seen = []
    original = getattr(Reading, name)

    def init(self, *args, **kwargs):
        original(self, *args, **kwargs)
        seen.append(self.pk)

    def from_db(cls, *args, **kwargs):
        obj = original(*args, **kwargs)
        seen.append(obj.pk)
        return obj

    monkeypatch.setattr(Reading, name, init if name == "__init__" else classmethod(from_db))
    assert _orm_rows.native_rows(queryset, FIELDS, ROWS, "replica", defer_hooks=True) is None
    assert seen == []
    objects = _orm_rows.native_rows(queryset, FIELDS, ROWS, "replica")
    assert seen == [7, 8]
    assert all(obj._state.db == "replica" for obj in objects)


@pytest.mark.parametrize("annotated", [False, True])
def test_late_from_db_without_fetch_mode(monkeypatch, annotated):
    queryset = Reading.objects.all()
    assert _orm_rows.native_supported(queryset, FIELDS)
    shape, rows = FIELDS, ROWS
    if annotated:
        shape = _orm_expressions.AnnotationRows((*FIELDS, "next_id"), (), FIELDS, ("next_id",), None)
        rows = [(*row, row[0] + 1) for row in ROWS]
    original = Reading.from_db

    def legacy(cls, db, field_names, values):
        assert field_names == list(FIELDS)
        obj = original(db, field_names, values)
        obj.loaded = obj.pk
        return obj

    monkeypatch.setattr(Reading, "from_db", classmethod(legacy))
    assert _orm_rows.native_rows(queryset, shape, rows, "replica", defer_hooks=True) is None
    warning = (
        pytest.warns(PendingDeprecationWarning, match="fetch_mode") if hasattr(models, "FETCH_ONE") else nullcontext()
    )
    with warning:
        objects = _orm_rows.native_rows(queryset, shape, rows, "replica")
    assert [obj.loaded for obj in objects] == [7, 8]
    if annotated:
        assert [obj.next_id for obj in objects] == [8, 9]


@pytest.mark.parametrize(
    ("owner", "name"),
    [
        (models.Model, "__init__"),
        (models.Model, "from_db"),
        (models.QuerySet, "db"),
        (ForeignKeyDeferredAttribute, "__set__"),
        (models.ForeignKey, "is_cached"),
        (ModelIterable, "__iter__"),
        (ValuesIterable, "__iter__"),
        (ValuesListIterable, "__iter__"),
        (FlatValuesListIterable, "__iter__"),
        (NamedValuesListIterable, "__iter__"),
        (query, "create_namedtuple_class"),
    ],
)
def test_wrapped_hooks_can_predate_the_first_import(monkeypatch, owner, name):
    querysets = {
        ValuesIterable: Link.objects.values(),
        ValuesListIterable: Link.objects.values_list(),
        FlatValuesListIterable: Link.objects.values_list("id", flat=True),
        NamedValuesListIterable: Link.objects.values_list(named=True),
        query: Link.objects.values_list(named=True),
    }
    queryset = querysets.get(owner, Link.objects.all())
    names = queryset._fields or ("id", "source_id", "target_id")
    original = getattr(owner, name)

    @wraps(original.fget if name == "db" else original)
    def hook(*args, **kwargs):
        raise AssertionError("The row check called an application hook.")

    if name == "from_db":
        hook = classmethod(hook)
    elif name == "db":
        hook = property(hook)
    monkeypatch.setattr(owner, name, hook)
    spec = spec_from_file_location("django_bolt._fresh_rows", _orm_rows.__file__)
    fresh = module_from_spec(spec)
    spec.loader.exec_module(fresh)
    assert not fresh.native_supported(queryset, names)


@pytest.mark.parametrize("name", ["__init__", "__new__", "__setattr__", "__getattribute__", "from_db", "label"])
@isolate_apps("tests")
def test_custom_model_hooks_stay_with_django(name, monkeypatch):
    class CustomReading(models.Model):
        label = models.TextField()

        class Meta:
            app_label = "tests"

    def hook(*args, **kwargs):
        raise AssertionError("The eligibility check must not call hooks.")

    queryset = CustomReading.objects.all()
    assert _orm_rows.native_supported(queryset, ("id", "label"))
    monkeypatch.setattr(CustomReading, name, property(hook) if name == "label" else hook)
    assert not _orm_rows.native_supported(queryset, ("id", "label"))


def test_eligibility_does_not_bind_custom_descriptors(monkeypatch):
    class Constructor:
        def __get__(self, obj, owner):
            raise AssertionError("The eligibility check must not invoke descriptors.")

    monkeypatch.setattr(Reading, "__init__", Constructor())
    assert not _orm_rows.native_supported(Reading.objects.all(), FIELDS)


@pytest.mark.parametrize(
    ("owner", "name"),
    [
        (models.Model, "__init__"),
        (models.Model, "from_db"),
        (models.QuerySet, "db"),
        (ForeignKeyDeferredAttribute, "__set__"),
        (models.ForeignKey, "is_cached"),
    ],
)
def test_row_checks_do_not_bind_class_descriptors(monkeypatch, owner, name):
    class Descriptor:
        def __get__(self, obj, cls):
            raise AssertionError("The row check bound an application descriptor.")

    queryset = Link.objects.all()
    monkeypatch.setattr(owner, name, Descriptor())
    assert not _orm_rows.native_supported(queryset, ("id", "source_id", "target_id"))


def test_nonstandard_model_data_stays_with_django():
    class CustomNamed(NamedValuesListIterable):
        def __iter__(self):
            return iter(())

    queryset = Reading.objects.all()
    assert not _orm_rows.native_supported(queryset, FIELDS[::-1])
    assert not _orm_rows.native_supported(queryset.only("label"), FIELDS[1::-1])
    assert not _orm_rows.native_supported(queryset.only("label"), ("id", "missing"))
    named = queryset.values_list("label", named=True)
    named._iterable_class = CustomNamed
    assert not _orm_rows.native_supported(named, ("label",))
    if hasattr(models, "FETCH_PEERS"):
        assert not _orm_rows.native_supported(queryset.fetch_mode(models.FETCH_PEERS), FIELDS)
    related = Reading(pk=1).link_set.all()
    assert not _orm_rows.native_supported(related, ("id", "source_id", "target_id"))


def test_deferred_columns_build_the_rows_of_django():
    queryset = Reading.objects.only("label")
    names = FIELDS[:-1]
    assert _orm_rows.native_supported(queryset, names)
    (row,) = _orm_rows.native_rows(queryset, names, [(1, "first")], "default")
    expected = Reading.from_db("default", list(names), (1, "first"))
    assert {k: v for k, v in vars(row).items() if k != "_state"} == {"id": 1, "label": "first"}
    assert vars(row).keys() == vars(expected).keys()
    assert row.get_deferred_fields() == expected.get_deferred_fields() == {FIELDS[-1]}
    assert (row._state.db, row._state.adding) == ("default", False)


@pytest.mark.parametrize("iterable", [ModelIterable, ValuesIterable])
def test_custom_iterable_stays_with_django(iterable, monkeypatch):
    queryset = Reading.objects.all() if iterable is ModelIterable else Reading.objects.values(*FIELDS)
    monkeypatch.setattr(iterable, "__iter__", lambda _self: iter(()))
    assert not _orm_rows.native_supported(queryset, FIELDS)


@pytest.mark.parametrize("bad_row", [(), (1, "short"), (1, "long", True, 4)])
def test_unexpected_column_count_is_an_error(bad_row):
    for queryset in [Reading.objects.all(), Reading.objects.values(*FIELDS)]:
        with pytest.raises(ValueError, match="column"):
            _orm_rows.native_rows(queryset, FIELDS, [bad_row], "default")


def test_descriptor_field_hook_is_never_bound_during_eligibility(monkeypatch):
    class Custom:
        def __get__(self, instance, cls):
            raise AssertionError("Row eligibility called an application descriptor.")

        def __set__(self, instance, value):
            raise AssertionError("Unexpected field assignment.")

    queryset = Reading.objects.all()
    assert _orm_rows.native_supported(queryset, FIELDS)
    monkeypatch.setattr(DeferredAttribute, "field", Custom(), raising=False)
    assert not _orm_rows.native_supported(queryset, FIELDS)


@isolate_apps("tests")
def test_field_class_identity_takes_precedence_over_module_name():
    class Custom(models.CharField):
        __module__ = models.CharField.__module__

    class CustomReading(models.Model):
        label = Custom(max_length=12)

        class Meta:
            app_label = "tests"

    assert not _orm_rows.native_supported(CustomReading.objects.all(), ("id", "label"))


def test_missing_descriptor_field_defers_to_django(monkeypatch):
    queryset = Reading.objects.all()
    assert _orm_rows.native_supported(queryset, FIELDS)
    monkeypatch.delattr(vars(Reading)["label"], "field")
    assert not _orm_rows.native_supported(queryset, FIELDS)
