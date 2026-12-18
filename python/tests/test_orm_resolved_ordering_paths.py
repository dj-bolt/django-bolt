"""Related models may supply a long list or a deep chain of ordering keys."""

from __future__ import annotations

import pytest
from django.core.exceptions import FieldError
from django.db import models
from django.db.backends.postgresql.base import DatabaseWrapper
from django.test.utils import isolate_apps

from django_bolt import _orm_native, _orm_resolved


def ordered_model(index, target, names):
    class Meta:
        app_label = "tests"
        ordering = names

    fields = {
        name.removeprefix("-"): models.ForeignKey(target, on_delete=models.CASCADE, related_name="+") for name in names
    }
    return type(f"Layer{index}", (models.Model,), {"__module__": __name__, "Meta": Meta, **fields})


@pytest.mark.parametrize("shape", ["siblings", "chain", "repeated"])
@isolate_apps("tests")
def test_related_ordering_tracks_join_identities_across_siblings(monkeypatch, shape):
    class Leaf(models.Model):
        rank = models.IntegerField()

        class Meta:
            app_label = "tests"
            ordering = ["rank"]

    names = [f"key{i}" if i % 2 else f"-key{i}" for i in range(67)]
    if shape == "chain":
        target = Leaf
        for index, name in enumerate(names):
            target = ordered_model(index, target, [name])
    else:
        target = ordered_model(0, Leaf, names)
        if shape == "repeated":
            # Django's loop check remembers earlier siblings in this expansion.
            target._meta.ordering = [*names, names[0]]

    class Root(models.Model):
        branch = models.ForeignKey(target, on_delete=models.CASCADE)

        class Meta:
            app_label = "tests"

    monkeypatch.setattr(_orm_native, "enabled", True)
    connection = DatabaseWrapper({"OPTIONS": {}})

    def compiler():
        return Root.objects.order_by("-branch").query.get_compiler(connection=connection)

    native = compiler()
    if shape == "repeated":
        with pytest.raises(FieldError, match="Infinite loop caused by ordering") as expected:
            compiler().as_sql()
        with pytest.raises(FieldError) as actual:
            _orm_resolved.compile_statement(native)
        assert actual.value.args == expected.value.args
    else:
        control = compiler()
        assert _orm_resolved.compile_statement(native) == control.as_sql()
        assert native.query.alias_refcount == control.query.alias_refcount
        assert native.query.table_map == control.query.table_map
