"""Match Django's treatment of model instances whose key is a relation."""

from __future__ import annotations

import pytest
from django.db import models
from django.db.models.fields.related_descriptors import ForeignKeyDeferredAttribute
from django.db.models.query_utils import DeferredAttribute
from django.test.utils import isolate_apps

from django_bolt import _orm_schema
from django_bolt._orm_native import _filter_plan, _Pending

from .test_orm_differential import POSTGRES, assert_compiles


@pytest.fixture
def related_models():
    with isolate_apps("tests"):

        class Place(models.Model):
            class Meta:
                app_label = "tests"

        class Restaurant(models.Model):
            place = models.OneToOneField(Place, models.CASCADE, primary_key=True)

            class Meta:
                app_label = "tests"

        yield Place, Restaurant


def filter_plan(model, kwargs):
    schema = _orm_schema.schema_for(model)
    state = _Pending(model, schema, schema.plan)
    return _filter_plan(state, (), kwargs, False)[1]


@pytest.mark.parametrize("key", ["restaurant", "restaurant__exact", "restaurant__in"])
def test_reverse_one_to_one_snapshots_loaded_keys(related_models, key):
    place, restaurant = related_models
    instance = restaurant(place_id=7)
    values = [instance, restaurant(place_id=11)]
    kwargs = {key: values if key.endswith("__in") else instance}
    expected = place.objects.filter(**kwargs)
    plan = filter_plan(place, kwargs)
    instance.place_id = 42
    values.clear()
    assert_compiles(plan, "all", expected.query)


def test_reverse_one_to_one_requires_loaded_keys(related_models):
    place, restaurant = related_models
    instance = restaurant()
    assert filter_plan(place, {"restaurant": instance}) is None
    with pytest.raises(ValueError, match="must be saved"):
        place.objects.filter(restaurant=instance)
    deferred = restaurant(place_id=models.DEFERRED)
    assert "place_id" in deferred.get_deferred_fields()
    assert filter_plan(place, {"restaurant": deferred}) is None


@pytest.mark.parametrize("descriptor", [ForeignKeyDeferredAttribute, DeferredAttribute])
def test_reverse_one_to_one_preserves_custom_key_access(related_models, monkeypatch, descriptor):
    place, restaurant = related_models
    instance = restaurant(place_id=7)
    original = descriptor.__get__
    seen = []

    def custom_key(self, obj, cls=None):
        if obj is instance:
            seen.append(obj)
            return 21
        return original(self, obj, cls)

    monkeypatch.setattr(descriptor, "__get__", custom_key)
    assert filter_plan(place, {"restaurant": instance}) is None
    assert not seen
    query = place.objects.filter(restaurant=instance).query
    assert query.get_compiler(connection=POSTGRES).as_sql()[1] == (21,)
    assert seen
