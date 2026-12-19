"""External field adapters run once, after Rust accepts the complete statement."""

from __future__ import annotations

import asyncio
from datetime import date

import django
import pytest
from django.core.serializers.json import DjangoJSONEncoder
from django.db import models
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models.sql import InsertQuery, UpdateQuery
from django.test.utils import isolate_apps

from django_bolt import _orm_native
from django_bolt._orm_resolved import compile_statement


@pytest.fixture
def postgres(monkeypatch):
    monkeypatch.setattr(_orm_native, "enabled", True)
    return DatabaseWrapper({"OPTIONS": {}})


@pytest.mark.parametrize("kind", ["create", "bulk", "update", "raw"])
@isolate_apps()
def test_callback_order_parameters_and_original_compiler(postgres, kind):
    calls = []

    class AdjustedInteger(models.IntegerField):
        def pre_save(self, obj, *, add):
            value = super().pre_save(obj, add)
            calls.append(("save", self.name, value))
            return value * 2

        def get_db_prep_save(self, value, *, connection):
            assert connection is postgres
            calls.append(("prepare", self.name, value))
            return super().get_db_prep_save(value + 1, connection)

        def get_placeholder(self, value, compiler, connection):
            assert compiler is active and connection is postgres
            calls.append(("sql", self.name, value))
            return "(%s + 5)"

        def get_placeholder_sql(self, value, compiler, connection):
            assert compiler is active and connection is postgres
            calls.append(("sql", self.name, value))
            return "(%s + %s)", (value, 5)

    class Pair(models.Model):
        first = AdjustedInteger()
        second = AdjustedInteger()
        created = models.IntegerField(db_default=2)

        class Meta:
            app_label = "worker_write"

    if kind == "update":
        query = Pair.objects.filter(pk=7).query.chain(UpdateQuery)
        query.add_update_values({"first": 1, "second": 2})
    else:
        query = InsertQuery(Pair)
        fields = [Pair._meta.get_field(name) for name in ("first", "second", "created")]
        rows = [Pair(first=1, second=2)]
        if kind == "bulk":
            rows.append(Pair(first=3, second=4))
        query.insert_values(fields, rows, raw=kind == "raw")
    active = query.clone().get_compiler(connection=postgres)
    expected = active.as_sql()
    expected_calls = calls.copy()
    calls.clear()
    active = query.get_compiler(connection=postgres)
    assert compile_statement(active) is None
    assert not calls
    assert compile_statement(active, extensions=True) == expected
    assert calls == expected_calls
    assert len(calls) == {"create": 6, "bulk": 12, "update": 4, "raw": 4}[kind]
    assert postgres.connection is None


@isolate_apps()
def test_custom_codec_keeps_bulk_parameter_types(postgres):
    class Entry(models.Model):
        body = models.JSONField(encoder=DjangoJSONEncoder)

        class Meta:
            app_label = "worker_write"

    query = InsertQuery(Entry)
    query.insert_values(
        [Entry._meta.get_field("body")],
        [Entry(body={"date": date(2024, 1, 2)}), Entry(body={"value": 2})],
    )
    expected = query.clone().get_compiler(connection=postgres).as_sql()
    compiler = query.get_compiler(connection=postgres)
    assert compile_statement(compiler) is None
    actual = compile_statement(compiler, extensions=True)
    assert repr(actual) == repr(expected)
    assert "UNNEST" in actual[0][0]


@pytest.mark.parametrize("source", ["invalid_column", "expression", "compiler", "async", "exception"])
@isolate_apps()
def test_decline_is_before_first_callback_and_errors_propagate(postgres, source, monkeypatch):
    calls = []

    class FailingInteger(models.IntegerField):
        def pre_save(self, obj, add):
            calls.append("save")
            raise ValueError("intentional error in application field")

    class Example(models.Model):
        first = FailingInteger()
        second = models.IntegerField()

        class Meta:
            app_label = "worker_write"

    query = InsertQuery(Example)
    obj = Example(first=3, second=4)
    field = Example._meta.get_field("second")
    query.insert_values([Example._meta.get_field("first"), field], [obj])
    compiler = query.get_compiler(connection=postgres)
    if source == "exception":
        with pytest.raises(ValueError, match="intentional error in application field"):
            compile_statement(compiler, extensions=True)
        assert calls == ["save"]
        return
    if source == "invalid_column":
        monkeypatch.setattr(field, "column", 'unsupported"identifier')
    if source == "expression":
        obj.second = models.F("second")
    if source == "compiler":
        monkeypatch.setattr(compiler, "as_sql", lambda: ())

    async def on_loop():
        return compile_statement(compiler, extensions=True)

    if source == "async":
        assert asyncio.run(on_loop()) is None
    else:
        assert compile_statement(compiler, extensions=True) is None
    assert not calls


@isolate_apps()
def test_pre_save_generating_an_expression_is_validated_once(postgres):
    calls = []

    class ComputedInteger(models.IntegerField):
        def pre_save(self, obj, add):
            calls.append("save")
            return models.F("value")

    class Example(models.Model):
        value = ComputedInteger()

        class Meta:
            app_label = "worker_write"

    query = InsertQuery(Example)
    query.insert_values([Example._meta.get_field("value")], [Example(value=1)])
    with pytest.raises(ValueError) as control:
        query.clone().get_compiler(connection=postgres).as_sql()
    calls.clear()
    with pytest.raises(ValueError) as native:
        compile_statement(query.get_compiler(connection=postgres), extensions=True)
    assert str(native.value) == str(control.value)
    assert calls == ["save"]


@isolate_apps()
def test_parent_insert_reads_only_inherited_loaded_columns(postgres, monkeypatch):
    class Parent(models.Model):
        title = models.CharField(max_length=40)
        boss = models.ForeignKey("self", on_delete=models.CASCADE, null=True)

        class Meta:
            app_label = "worker_write"

    class Proxy(Parent):
        class Meta:
            app_label = "worker_write"
            proxy = True

    class Child(Proxy):
        active = models.BooleanField()

        class Meta:
            app_label = "worker_write"

    class Grandchild(Child):
        class Meta:
            app_label = "worker_write"

    def forbidden(*args, **kwargs):
        raise AssertionError("A parent insert invoked a custom descriptor or loaded a deferred column.")

    for model in (Child, Grandchild):
        obj = model(title="inherited", boss_id=7, active=True)
        query = InsertQuery(Parent)
        query.insert_values([Parent._meta.get_field("title"), Parent._meta.get_field("boss")], [obj])
        expected = query.clone().get_compiler(connection=postgres).as_sql()
        compiler = query.get_compiler(connection=postgres)
        assert compile_statement(compiler) is None
        assert compile_statement(compiler, extensions=True) == expected
        with monkeypatch.context() as patch:
            patch.setattr(Proxy, "title", property(forbidden))
            assert compile_statement(compiler, extensions=True) is None
        with monkeypatch.context() as patch:
            patch.setattr(Child._meta.pk.remote_field, "parent_link", False)
            assert compile_statement(compiler, extensions=True) is None
        with monkeypatch.context() as patch:
            patch.setattr(model, "refresh_from_db", forbidden)
            del obj.__dict__["boss_id"]
            assert compile_statement(compiler, extensions=True) is None
    assert postgres.connection is None


@pytest.mark.skipif(django.VERSION < (6, 0), reason="Django 6 rejects an unsaved deferred field before fetching.")
@isolate_apps()
def test_unsaved_insert_preserves_deferred_field_error_without_loading(postgres, monkeypatch):
    class Item(models.Model):
        value = models.IntegerField()

        class Meta:
            app_label = "worker_write"

    def forbidden(*args, **kwargs):
        raise AssertionError("Compiling an INSERT attempted a deferred fetch.")

    monkeypatch.setattr(Item, "refresh_from_db", forbidden)
    obj = Item()
    del obj.__dict__["value"]
    query = InsertQuery(Item)
    query.insert_values([Item._meta.get_field("value")], [obj])
    with pytest.raises(AttributeError) as control:
        query.clone().get_compiler(connection=postgres).as_sql()
    compiler = query.get_compiler(connection=postgres)
    assert compile_statement(compiler) is None
    with pytest.raises(AttributeError) as native:
        compile_statement(compiler, extensions=True)
    assert native.value.args == control.value.args

    obj.pk = 7
    assert compile_statement(compiler, extensions=True) is None
    assert postgres.connection is None


@isolate_apps()
def test_unsaved_related_update_formats_the_model_once_on_worker(postgres, monkeypatch):
    calls = []

    class Parent(models.Model):
        class Meta:
            app_label = "worker_write"

    class Category(Parent):
        name = models.CharField(max_length=40)

        def __str__(self):
            calls.append(self.name)
            return self.name

        class Meta:
            app_label = "worker_write"

    class Item(models.Model):
        category = models.ForeignKey(Category, on_delete=models.CASCADE)

        class Meta:
            app_label = "worker_write"

    query = Item.objects.filter(pk=1).query.chain(UpdateQuery)
    query.add_update_values({"category": Category(name="unsaved")})
    with pytest.raises(ValueError) as control:
        query.clone().get_compiler(connection=postgres).as_sql()
    expected = calls.copy()
    calls.clear()
    compiler = query.get_compiler(connection=postgres)
    assert compile_statement(compiler) is None
    assert not calls
    with pytest.raises(ValueError) as native:
        compile_statement(compiler, extensions=True)
    assert native.value.args == control.value.args
    assert calls == expected

    def forbidden(*args, **kwargs):
        raise AssertionError("An overridden preparation hook was called.")

    monkeypatch.setattr(Category, "prepare_database_save", forbidden)
    assert compile_statement(compiler, extensions=True) is None
    assert postgres.connection is None


@pytest.mark.parametrize("pk", [None, 4])
@isolate_apps()
def test_model_assigned_to_scalar_column_formats_once_before_send(postgres, pk):
    calls = []

    class Item(models.Model):
        size = models.FloatField()

        def __str__(self):
            calls.append(self.pk)
            return f"Item {self.pk}"

        class Meta:
            app_label = "worker_write"

    obj = Item(pk=pk)
    obj.size = obj
    query = Item.objects.filter(pk=4).query.chain(UpdateQuery)
    query.add_update_values({"size": obj})
    with pytest.raises(TypeError) as control:
        query.clone().get_compiler(connection=postgres).as_sql()
    calls.clear()
    compiler = query.get_compiler(connection=postgres)
    assert compile_statement(compiler) is None
    assert not calls
    with pytest.raises(TypeError) as native:
        compile_statement(compiler, extensions=True)
    assert native.value.args == control.value.args
    assert calls == [pk]
    assert postgres.connection is None


@isolate_apps()
def test_shared_ancestor_insert_keeps_each_parent_column(postgres):
    class Ancestor(models.Model):
        label = models.CharField(max_length=16)

        class Meta:
            app_label = "worker_write"

    class Left(Ancestor):
        left_link = models.OneToOneField(Ancestor, models.CASCADE, parent_link=True)

        class Meta:
            app_label = "worker_write"

    class Right(Ancestor):
        right_link = models.OneToOneField(Ancestor, models.CASCADE, parent_link=True)

        class Meta:
            app_label = "worker_write"

    class Child(Left, Right):
        class Meta:
            app_label = "worker_write"

    obj = Child(label="shared", left_link_id=11, right_link_id=11)
    for parent, column in ((Ancestor, "label"), (Left, "left_link"), (Right, "right_link")):
        query = InsertQuery(parent)
        query.insert_values([parent._meta.get_field(column)], [obj])
        expected = query.clone().get_compiler(connection=postgres).as_sql()
        compiler = query.get_compiler(connection=postgres)
        assert compile_statement(compiler) is None
        assert compile_statement(compiler, extensions=True) == expected
    assert postgres.connection is None


@isolate_apps()
def test_inherited_primary_key_assignment_never_loads_a_deferred_link(postgres, monkeypatch):
    class Parent(models.Model):
        name = models.CharField(max_length=12)

        class Meta:
            app_label = "worker_write"

    class Venue(Parent):
        active = models.BooleanField()

        class Meta:
            app_label = "worker_write"

    class Note(models.Model):
        venue = models.ForeignKey(Venue, on_delete=models.CASCADE)

        class Meta:
            app_label = "worker_write"

    venue = Venue(parent_ptr_id=11)
    query = Note.objects.filter(pk=20).query.chain(UpdateQuery)
    query.add_update_values({"venue": venue})
    actual = compile_statement(query.get_compiler(connection=postgres))
    assert actual == query.clone().get_compiler(connection=postgres).as_sql()

    def forbidden(*args, **kwargs):
        raise AssertionError("An overridden parent method was called.")

    with monkeypatch.context() as patch:
        patch.setattr(Parent, "prepare_database_save", forbidden)
        assert compile_statement(query.get_compiler(connection=postgres)) is None
    del venue.__dict__["parent_ptr_id"]
    monkeypatch.setattr(Venue, "refresh_from_db", forbidden)
    assert compile_statement(query.get_compiler(connection=postgres)) is None


@isolate_apps()
def test_foreign_and_primary_key_conversion_stays_on_the_worker(postgres):
    calls = []

    class Code(models.CharField):
        def __init__(self, **kwargs):
            super().__init__(max_length=12, **kwargs)

        def get_db_prep_save(self, value, connection):
            calls.append(value)
            return value.upper()

    class Parent(models.Model):
        code = Code(primary_key=True)

        class Meta:
            app_label = "worker_write"

    class Child(models.Model):
        parent = models.ForeignKey(Parent, on_delete=models.CASCADE)

        class Meta:
            app_label = "worker_write"

    for model, name, obj in ((Parent, "code", Parent(code="raw")), (Child, "parent", Child(parent_id="raw"))):
        query = InsertQuery(model)
        query.insert_values([model._meta.get_field(name)], [obj])
        compiler = query.get_compiler(connection=postgres)
        calls.clear()
        assert compile_statement(compiler) is None
        assert not calls
        statement = compile_statement(compiler, extensions=True)
        assert calls == ["raw"]
        assert statement == query.clone().get_compiler(connection=postgres).as_sql()
        assert statement[0][1] == ("RAW",)


@isolate_apps()
def test_default_only_custom_auto_primary_key(postgres):
    class ID(models.BigAutoField):
        def from_db_value(self, value, expression, connection):
            raise AssertionError("The INSERT renderer must not hydrate returned values.")

    class Item(models.Model):
        id = ID(primary_key=True)

        class Meta:
            app_label = "worker_write"

    query = InsertQuery(Item)
    query.insert_values([], [Item()])
    compiler = query.get_compiler(connection=postgres)
    compiler.returning_fields = [Item._meta.pk]
    assert compile_statement(compiler) is None
    expected = compiler.as_sql()
    assert compile_statement(compiler, extensions=True) == expected
    assert "VALUES (DEFAULT)" in expected[0][0]


@isolate_apps()
def test_worker_preflights_zero_argument_functions_for_custom_pk(postgres):
    class Created(models.DateTimeField):
        db_returning = True

        def __init__(self, **kwargs):
            super().__init__(default=models.functions.Now, **kwargs)

    class Event(models.Model):
        stamp = Created(primary_key=True)

        class Meta:
            app_label = "worker_write"

    query = InsertQuery(Event)
    query.insert_values([Event._meta.pk], [Event(), Event()])
    compiler = query.get_compiler(connection=postgres)
    compiler.returning_fields = [Event._meta.pk]
    assert compile_statement(compiler) is None
    expected = compiler.as_sql()
    actual = compile_statement(compiler, extensions=True)
    assert actual == expected
    assert actual[0][0].count("STATEMENT_TIMESTAMP()") == 2


@isolate_apps()
def test_worker_custom_updates_keep_join_filters_and_proxy_descriptors(postgres, monkeypatch):
    calls = []

    class Percent(models.IntegerField):
        def get_db_prep_save(self, value, connection):
            calls.append(value)
            return super().get_db_prep_save(value * 100, connection)

    class Owner(models.Model):
        code = models.CharField(max_length=10)

        class Meta:
            app_label = "worker_write"

    class Entry(models.Model):
        owner = models.ForeignKey(Owner, on_delete=models.CASCADE)
        score = Percent()

        class Meta:
            app_label = "worker_write"

    class Display(Entry):
        class Meta:
            app_label = "worker_write"
            proxy = True

    query = InsertQuery(Display)
    query.insert_values([Entry._meta.get_field("score")], [Entry(score=1), Display(score=2)])
    update = Display.objects.filter(owner__code="match").query.chain(UpdateQuery)
    update.add_update_values({"score": 3})
    update.clear_select_clause()
    for candidate, values in ((query, [1, 2]), (update, [3])):
        expected = candidate.clone().get_compiler(connection=postgres).as_sql()
        calls.clear()
        statement = compile_statement(candidate.get_compiler(connection=postgres), extensions=True)
        assert statement == expected
        assert calls == values

    def unexpected(obj):
        raise AssertionError("overridden descriptor")

    calls.clear()
    monkeypatch.setattr(Display, "score", property(unexpected))
    assert compile_statement(query.get_compiler(connection=postgres), extensions=True) is None
    assert not calls


@isolate_apps()
def test_inherited_update_requires_a_shared_primary_key_before_select(postgres):
    class Parent(models.Model):
        label = models.CharField(max_length=15)

        class Meta:
            app_label = "worker_write"

    class Child(Parent):
        key = models.UUIDField(primary_key=True)
        active = models.BooleanField()

        class Meta:
            app_label = "worker_write"

    query = Child.objects.filter(label="before").query.chain(UpdateQuery)
    query.add_update_values({"active": True, "label": "after"})
    query.clear_select_clause()
    compiler = query.get_compiler(connection=postgres)
    assert compile_statement(compiler) is None
    assert compile_statement(compiler, extensions=True) is None
    assert query.related_ids is None
    assert postgres.connection is None


@isolate_apps()
def test_bulk_case_custom_preparation_is_per_value_only(postgres, monkeypatch):
    calls = []

    class Payload(models.JSONField):
        def get_prep_value(self, value):
            calls.append(value)
            return {"prepared": value}

    class Document(models.Model):
        data = Payload(null=True)
        number = models.IntegerField()

        class Meta:
            app_label = "worker_write"

    field = Document._meta.get_field("data")
    cases = models.Case(
        models.When(pk=1, then=models.Value({"tag": "a"}, output_field=field)),
        models.When(pk=2, then=models.Value({"tag": "b"}, output_field=field)),
        models.When(pk=3, then=models.Value(None, output_field=field)),
        output_field=field,
    )
    query = Document.objects.filter(pk__in=[1, 2, 3]).query.chain(UpdateQuery)
    query.add_update_values({"data": models.functions.Cast(cases, output_field=field), "number": 2})
    query.clear_select_clause()
    expected = query.clone().get_compiler(connection=postgres).as_sql()
    expected_calls = calls.copy()
    calls.clear()
    compiler = query.get_compiler(connection=postgres)
    assert compile_statement(compiler) is None
    assert not calls
    actual = compile_statement(compiler, extensions=True)
    assert repr(actual) == repr(expected)
    assert calls == expected_calls == [{"tag": "a"}, {"tag": "b"}]

    calls.clear()
    # A later unsupported assignment must decline the entire UPDATE before
    # the first custom CASE branch prepares a value.
    monkeypatch.setattr(Document._meta.get_field("number"), "column", 'unsupported"name')
    assert compile_statement(compiler, extensions=True) is None
    assert not calls
