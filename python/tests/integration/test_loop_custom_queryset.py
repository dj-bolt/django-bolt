"""Exercise a single custom manager and QuerySet through the loop ORM."""

import django
import pytest
from django.db import NotSupportedError, connections, models
from django.db.models.signals import post_delete, post_save
from django.test import override_settings
from django.test.utils import isolate_apps

from django_bolt import BoltAPI, async_orm
from django_bolt.testing import TestClient

from . import test_async_orm_on_loop_postgres as pg

on_loop = pg.on_loop
pytestmark = pytest.mark.postgres


@pytest.fixture
def labels(on_loop):
    with isolate_apps("tests"), override_settings(BOLT_ASYNC_ORM_WRITES_ON_LOOP=True):

        class Named(models.QuerySet):
            def named(self, name):
                return self.filter(name=name)

        class LabelQuerySet(Named):
            def visible(self):
                return self.filter(visible=True)

        class Labels(models.Manager.from_queryset(LabelQuerySet)):
            def hidden(self):
                return self.filter(visible=False)

        class Label(models.Model):
            name = models.CharField(max_length=80, unique=True)
            visible = models.BooleanField(default=True)
            objects = Labels()

            class Meta:
                app_label = "tests"
                base_manager_name = "objects"

        class Entry(models.Model):
            name = models.CharField(max_length=80)
            label = models.ForeignKey(Label, on_delete=models.CASCADE, related_name="entries")
            objects = Named.as_manager()

            class Meta:
                app_label = "tests"
                base_manager_name = "objects"

        with connections[pg.ALIAS].schema_editor() as editor:
            editor.create_model(Label)
            editor.create_model(Entry)
        yield Label, Entry
    async_orm.configure()


@pytest.mark.parametrize("on_loop", [{}, {"server_side_binding": True, "prepare_threshold": 1}], indirect=True)
def test_helpers_keep_filters_and_custom_manager_across_operations(labels):
    api = BoltAPI()
    label, entry = labels

    @api.get("/helpers")
    async def run():
        manager = label.objects.db_manager(pg.ALIAS)
        qs = manager.visible()
        entries = entry.objects.using(pg.ALIAS)
        # A thread fallback here would lose the pending rows, and must raise.
        async with async_orm.atomic(pg.ALIAS) as tx:
            a = await qs.acreate(name="A")
            b, hidden = await qs.abulk_create([label(name="B"), label(name="C", visible=False)], batch_size=1)
            assert await tx.all(manager.hidden()) == [hidden]
            assert await tx.get(qs.named("B")) == b
            assert await tx.update(qs.named("C"), name="outside-filter") == 0
            assert await qs.named("C").aupdate(name="outside-filter") == 0
            b.name = "updated"
            hidden.name = "outside-filter"
            assert await qs.abulk_update([b, hidden], ["name"], batch_size=1) == 1
            assert (await manager.hidden().aget()).name == "C"
            assert await qs.aget_or_create(name="updated") == (b, False)
            assert await qs.aupdate_or_create(pk=b.pk, defaults={"name": "B"}) == (b, False)
            assert (await qs.named("B").aget()).pk == b.pk
            ordered = qs.order_by("name")
            assert [obj async for obj in ordered] == [a, b]
            assert await ordered.afirst() == a
            assert await qs.aaggregate(n=models.Count("pk")) == {"n": 2}
            assert await qs.ain_bulk() == {a.pk: a, b.pk: b}
            if django.VERSION >= (6, 1):
                assert await qs.values_list("name", flat=True).ain_bulk() == {a.pk: "A", b.pk: "B"}
            item = await entries.acreate(name="attached", label_id=a.pk)
            await entries.acreate(name="excluded", label_id=a.pk)
            parent = await qs.prefetch_related(models.Prefetch("entries", queryset=entries.named("attached"))).aget(
                pk=a.pk
            )
            assert list(parent.entries.all()) == [item]
            assert await qs.named("A").adelete() == (3, {label._meta.label: 1, entry._meta.label: 2})
            assert not await entries.aexists()
        assert await qs.aget() == b
        assert await manager.hidden().acount() == 1
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/helpers")
        assert response.status_code == 200, response.text


def test_live_query_overrides_and_signal_listeners_are_never_bypassed(labels, monkeypatch):
    api = BoltAPI()
    label, _ = labels
    signals = []

    def receive(sender, instance, **kwargs):
        signals.append(instance.name)

    def dynamic_queryset(manager):
        raise AssertionError(f"must not resolve a custom descriptor on {type(manager)}")

    @api.get("/hooks")
    async def run():
        qs = label.objects.using(pg.ALIAS)
        first = await qs.acreate(name="first")
        assert await qs.aupdate(name="updated") == 1
        with monkeypatch.context() as patch:
            patch.setattr(type(qs), "update", lambda _self, **_kwargs: 42)
            assert await qs.aupdate(name="ignored") == 42
            async with async_orm.atomic(pg.ALIAS) as tx:
                with pytest.raises(NotSupportedError):
                    await qs.aupdate(name="ignored")
                with pytest.raises(NotSupportedError):
                    await tx.update(qs, name="ignored")
        with monkeypatch.context() as patch:
            patch.setitem(vars(qs), "delete", lambda: (0, {"custom": 0}))
            assert await qs.adelete() == (0, {"custom": 0})
            async with async_orm.atomic(pg.ALIAS):
                with pytest.raises(NotSupportedError):
                    await qs.adelete()
        with monkeypatch.context() as patch:
            patch.setattr(type(label._base_manager), "_queryset_class", property(dynamic_queryset))
            async with async_orm.atomic(pg.ALIAS):
                with pytest.raises(NotSupportedError):
                    await qs.acreate(name="ignored")
        post_save.connect(receive, sender=label)
        post_delete.connect(receive, sender=label)
        try:
            async with async_orm.atomic(pg.ALIAS):
                with pytest.raises(NotSupportedError):
                    await qs.acreate(name="ignored")
                with pytest.raises(NotSupportedError):
                    await qs.adelete()
                assert (await qs.aget(pk=first.pk)).name == "updated"
            assert signals == []
            obj = await qs.acreate(name="second")
            assert (await qs.filter(pk=obj.pk).adelete())[0] == 1
            assert signals == ["second", "second"]
        finally:
            post_save.disconnect(receive, sender=label)
            post_delete.disconnect(receive, sender=label)
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/hooks")
        assert response.status_code == 200, response.text
