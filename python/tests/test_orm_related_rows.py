"""Check model state, missing rows and the order of Django's relationship caches."""

from __future__ import annotations

import pytest
from django.db import models
from django.db.models import query
from django.db.models.signals import post_init
from django.test.utils import isolate_apps

from django_bolt import _core, _orm_rows


class Place(models.Model):
    name = models.TextField()
    code = models.CharField(max_length=20, primary_key=True)

    class Meta:
        app_label = "orm_related_rows"


class Owner(models.Model):
    place = models.ForeignKey(Place, models.CASCADE, null=True)
    second = models.ForeignKey(Place, models.CASCADE, null=True, related_name="+")

    class Meta:
        app_label = "orm_related_rows"


class Card(models.Model):
    owner = models.OneToOneField(Owner, models.CASCADE, related_name="card", related_query_name="by_card", null=True)

    class Meta:
        app_label = "orm_related_rows"


OWNER = ("id", "place_id", "second_id")
PLACE = ("name", "code")
CARD = ("id", "owner_id")
HOLDER = Card._meta.get_field("owner")
LAND = Owner._meta.get_field("place")
SECOND = Owner._meta.get_field("second")
TREE = ((0, HOLDER, OWNER), (1, LAND, PLACE), (1, SECOND, PLACE))
ROWS = [
    (8, 7, 7, "a", "a", None, "a", None, "a"),
    (9, 7, 7, "a", None, "the place", "a", None, None),
    (10, None, None, None, None, None, None, None, None),
]


def test_nested_links_follow_pk_position_and_do_not_share_objects():
    source = Card.objects.all()
    if hasattr(models, "FETCH_RAISE"):
        source = source.fetch_mode(models.FETCH_RAISE)
    shape = _orm_rows.related_shape(source, CARD, TREE)
    assert shape is not None
    a, b, c = _orm_rows.native_rows(source, shape, ROWS, "replica")
    assert type(a) is Card and type(a.owner) is Owner and type(a.owner.place) is Place
    assert a.owner.place.name is None and a.owner.place.pk == "a"
    assert a.owner.card is a and b.owner.card is b and c.owner is None
    assert list(a.owner._state.fields_cache) == ["place", "second", "card"]
    assert a.owner.place == a.owner.second and a.owner.place is not a.owner.second
    assert b.owner.place.name == "the place" and b.owner.second is None
    assert a.owner == b.owner and a.owner is not b.owner
    assert c._state.fields_cache == {"owner": None}
    for obj in (a, b, c, a.owner, b.owner, a.owner.place, b.owner.place):
        assert not obj._state.adding and obj._state.db == "replica"
        if hasattr(models, "FETCH_RAISE"):
            assert obj._state.fetch_mode is models.FETCH_RAISE
    a.owner.place_id = "x"
    assert "place" not in a.owner._state.fields_cache
    assert _orm_rows.native_rows(source, shape, [], "replica") == []


def test_reverse_one_to_one_uses_the_accessor_and_preserves_null():
    source = Owner.objects.all()
    shape = _orm_rows.related_shape(source, OWNER, ((0, HOLDER.remote_field, CARD),))
    assert shape is not None
    one, two = _orm_rows.native_rows(source, shape, [(5, None, None, 3, 5), (6, None, None, None, None)], "default")
    assert one.card.pk == 3 and one.card.owner is one
    assert two._state.fields_cache == {"card": None}
    with pytest.raises(Card.DoesNotExist):
        _ = two.card


def test_nested_back_reference_sets_cache_in_django_order():
    source = Card.objects.all()
    children = ((0, HOLDER, OWNER), (1, HOLDER.remote_field, CARD))
    shape = _orm_rows.related_shape(source, CARD, children)
    assert shape is not None
    (obj,) = _orm_rows.native_rows(source, shape, [(2, 1, 1, None, None, 2, 1)], "default")
    assert obj.owner.card is obj


def test_signal_registered_after_compile_keeps_django_population_order():
    source = Card.objects.all()
    shape = _orm_rows.related_shape(source, CARD, TREE)
    assert shape is not None
    seen = []

    def note(sender, instance, **kwargs):
        if sender in (Card, Owner, Place):
            seen.append((sender, instance.pk))

    post_init.connect(note)
    try:
        assert _orm_rows.related_shape(source, CARD, TREE) is None
        assert _orm_rows.native_rows(source, shape, ROWS, "replica", defer_hooks=True) is None
        assert not seen
        a, b, c = _orm_rows.native_rows(source, shape, ROWS, "replica")
        assert seen == [
            (Card, 8),
            (Owner, 7),
            (Place, "a"),
            (Place, "a"),
            (Card, 9),
            (Owner, 7),
            (Place, "a"),
            (Card, 10),
        ]
        assert a.owner.place.name is None and a.owner.card is a
        assert b.owner.second is None and c.owner is None
    finally:
        post_init.disconnect(note)


@pytest.mark.parametrize("field", [HOLDER, HOLDER.remote_field, LAND])
def test_late_cache_override_uses_current_field_setter(monkeypatch, field):
    source = Card.objects.all()
    shape = _orm_rows.related_shape(source, CARD, TREE)
    assert shape is not None
    seen = []
    original = field.set_cached_value

    def track(instance, value):
        seen.append(instance.pk)
        return original(instance, value)

    monkeypatch.setattr(field, "set_cached_value", track)
    assert _orm_rows.related_shape(source, CARD, TREE) is None
    assert _orm_rows.native_rows(source, shape, ROWS, "replica", defer_hooks=True) is None
    assert not seen
    a, b, c = _orm_rows.native_rows(source, shape, ROWS, "replica")
    assert seen == ([8, 9, 10] if field is HOLDER else [7, 7])
    assert a.owner.card is a and b.owner.second is None and c.owner is None


@isolate_apps("tests")
def test_preserve_custom_child_constructors():
    class Custom(models.Model):
        class Meta:
            app_label = "tests"

        def __init__(self, *args, **kwargs):
            raise AssertionError("The guard must never construct the child.")

    class Parent(models.Model):
        link = models.ForeignKey(Custom, models.CASCADE)

        class Meta:
            app_label = "tests"

    related = ((0, Parent._meta.get_field("link"), ("id",)),)
    assert _orm_rows.related_shape(Parent.objects.all(), ("id", "link_id"), related) is None


def test_related_population_hooks_are_checked_without_binding(monkeypatch):
    class Hook:
        def __get__(self, *args):
            raise AssertionError("The guard must never bind the hook.")

    source = Card.objects.all()
    assert _orm_rows.related_shape(source, CARD, TREE) is not None
    monkeypatch.setattr(query.RelatedPopulator, "populate", Hook())
    assert _orm_rows.related_shape(source, CARD, TREE) is None


def test_related_builder_rejects_inconsistent_layouts():
    definition = (Card, CARD)
    child = (0, Owner, OWNER, 0, "owner", "card")
    options = ("default", models.base.ModelState, None, models.DEFERRED)
    with pytest.raises(ValueError, match="number of columns"):
        _core._orm_related_rows(definition, (child,), [(2, 1)], *options)
    with pytest.raises(ValueError, match="parent"):
        _core._orm_related_rows(definition, ((1, *child[1:]),), [], *options)
    with pytest.raises(ValueError, match="primary key"):
        _core._orm_related_rows(definition, ((0, Owner, OWNER, 3, "owner", "card"),), [], *options)
