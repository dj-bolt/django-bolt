from __future__ import annotations

import pytest
from django.db import models, router
from django.db.utils import ConnectionRouter
from django.test.utils import isolate_apps

from django_bolt import _orm_save
from django_bolt._orm_queryset import has_routers


def bomb(*args, **kwargs):
    raise AssertionError("Eligibility executed a router hook")


class Schema:
    allow_migrate = bomb


@pytest.fixture
def migration(monkeypatch):
    active = Schema()
    monkeypatch.setitem(vars(router), "routers", [active])
    assert not has_routers()
    return active


@pytest.mark.parametrize("name", ["db_for_read", "db_for_write", "allow_relation"])
@pytest.mark.parametrize("where", ["instance", "type", "inherited", "mixed", "global", "router"])
def test_live_router_overrides(migration, monkeypatch, where, name):
    with monkeypatch.context() as patch:
        if where == "instance":
            patch.setattr(migration, name, bomb, raising=False)
        elif where == "type":
            patch.setattr(Schema, name, property(bomb), raising=False)
        elif where == "inherited":
            base = type("Base", (), {name: property(bomb)})
            patch.setattr(router, "routers", [type("Child", (base,), {})()])
        elif where == "mixed":
            patch.setattr(router, "routers", [migration, type("Other", (), {name: bomb})()])
        elif where == "global":
            patch.setattr(ConnectionRouter, name, property(bomb))
        else:
            patch.setitem(vars(router), name, bomb)
        assert has_routers()
    assert not has_routers()


@pytest.mark.parametrize("hook", ["__getattr__", "__getattribute__", "__dict__"])
def test_dynamic_router_does_not_run(migration, monkeypatch, hook):
    cls = type("Dynamic", (), {hook: property(bomb) if hook == "__dict__" else bomb})
    monkeypatch.setattr(router, "routers", [cls()])
    assert has_routers()


@pytest.mark.parametrize("key", ["db_for_read", "db_for_write", "allow_relation", "__dict__"])
def test_mapping_key_is_not_compared(migration, key):
    class Strange:
        def __hash__(self):
            return hash(key)

        __eq__ = bomb

    # A shared key table can compare Strange with a route name left by
    # an earlier Schema instance before the eligibility check runs.
    migration.__dict__ = {Strange(): 42}
    assert has_routers()


def test_lazy_router_source(migration, monkeypatch):
    class Unresolved:
        __iter__ = bomb

    monkeypatch.delitem(vars(router), "routers")
    monkeypatch.setitem(vars(router), "_routers", Unresolved())
    assert has_routers()
    assert "routers" not in vars(router)


def test_unusual_dictionary(migration):
    class Strange(dict):
        __iter__ = __contains__ = bomb

    migration.__dict__ = Strange()
    assert has_routers()


def test_foreign_dict_descriptor(migration, monkeypatch):
    class Opaque:
        __dict__ = Schema.__dict__["__dict__"]

    monkeypatch.setattr(router, "routers", [Opaque()])
    assert has_routers()


def test_hidden_method_in_slots(migration, monkeypatch):
    class Slotted:
        __slots__ = ("__dict__", "db_for_write")

    monkeypatch.setattr(router, "routers", [Slotted()])
    assert has_routers()


def test_empty_then_late_registration(migration, monkeypatch):
    monkeypatch.setattr(router, "routers", [])
    assert not has_routers()
    router.routers.extend([Schema(), migration])
    assert not has_routers()
    migration.allow_relation = bomb
    assert has_routers()


@isolate_apps()
def test_safe_foreign_key_assignment_rechecks_live_relation_hook(migration, monkeypatch):
    class Owner(models.Model):
        class Meta:
            app_label = "tests"

    class Item(models.Model):
        owner = models.ForeignKey(Owner, on_delete=models.CASCADE)

        class Meta:
            app_label = "tests"

    owner = Owner(pk=1)
    owner._state.db = "default"
    field = Item._meta.get_field("owner")
    assert _orm_save._safe_relation(field, owner)
    assert Item(owner=owner).owner_id == 1
    monkeypatch.setattr(migration, "allow_relation", lambda _left, _right: False, raising=False)
    assert not _orm_save._safe_relation(field, owner)
    with pytest.raises(ValueError, match="database router"):
        Item(owner=owner)


@pytest.mark.parametrize("hook", ["__getattribute__", "__getattr__"])
def test_dynamic_connection_router(migration, monkeypatch, hook):
    with monkeypatch.context() as patch:
        patch.setattr(ConnectionRouter, hook, bomb, raising=False)
        assert has_routers()
    assert not has_routers()


@pytest.mark.parametrize("case", ["dict", "key"])
def test_connection_router_does_not_execute_dictionary_hooks(migration, monkeypatch, case):
    class Dynamic(dict):
        __contains__ = get = __iter__ = bomb

    class Key:
        def __hash__(self):
            return hash("db_for_read")

        __eq__ = bomb

    with monkeypatch.context() as patch:
        data = dict(vars(router))
        if case == "dict":
            data = Dynamic(data)
        else:
            data[Key()] = None
        patch.setattr(router, "__dict__", data)
        assert has_routers()
    assert not has_routers()
