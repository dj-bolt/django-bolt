"""Compare worker field hooks with the installed Django compiler."""

from __future__ import annotations

import django
import pytest
from django.db import models
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models.constants import OnConflict
from django.db.models.sql import InsertQuery, UpdateQuery
from django.test.utils import isolate_apps

from django_bolt import _orm_native
from django_bolt._orm_resolved import compile_statement


@pytest.fixture
def postgres(monkeypatch):
    monkeypatch.setattr(_orm_native, "enabled", True)
    return DatabaseWrapper({"OPTIONS": {}})


@pytest.mark.skipif(django.VERSION >= (6, 0), reason="Django 6 rejects virtual UPDATE targets before compilation.")
@pytest.mark.parametrize("key", [(None, None), (1, None), (None, 2), (1, 2)])
@isolate_apps()
def test_legacy_virtual_update_runs_model_validation_in_assignment_order(postgres, monkeypatch, key):
    calls = []

    class Prepared(models.IntegerField):
        def get_db_prep_save(self, value, connection):
            calls.append(("prepare", value))
            return super().get_db_prep_save(value, connection)

    class Tenant(models.Model):
        class Meta:
            app_label = "field_hook"

    class Account(models.Model):
        pk = models.CompositePrimaryKey("tenant_id", "number")
        tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE)
        number = models.IntegerField()

        def __str__(self):
            calls.append(("format", self.pk))
            return str(self.pk)

        class Meta:
            app_label = "field_hook"

    class Item(models.Model):
        score = Prepared()
        tenant_id = models.IntegerField()
        account_number = models.IntegerField()
        account = models.ForeignObject(
            Account,
            on_delete=models.CASCADE,
            from_fields=("tenant_id", "account_number"),
            to_fields=("tenant_id", "number"),
        )

        class Meta:
            app_label = "field_hook"

    def compiler():
        query = Item.objects.filter(pk=7).query.chain(UpdateQuery)
        query.add_update_values({"score": 4, "account": Account(pk=key)})
        return query.get_compiler(connection=postgres)

    with pytest.raises((ValueError, AttributeError)) as control:
        compiler().as_sql()
    expected = calls.copy()
    calls.clear()
    target = compiler()
    assert compile_statement(target) is None
    assert not calls
    with pytest.raises(type(control.value)) as native:
        compile_statement(target, extensions=True)
    assert native.value.args == control.value.args
    assert calls == expected

    def custom_prepare(self, field):
        raise AssertionError("Custom preparation ran during eligibility checks.")

    calls.clear()
    monkeypatch.setattr(Account, "prepare_database_save", custom_prepare)
    assert compile_statement(compiler(), extensions=True) is None
    assert not calls
    assert postgres.connection is None


@pytest.mark.parametrize("joined", [False, True])
@pytest.mark.parametrize("change", ["append", "replace", "parameter"])
@isolate_apps()
def test_update_placeholder_can_change_the_filter_before_send(postgres, joined, change):
    calls = []

    def adjust(compiler):
        calls.append(compiler.query.base_table)
        if change == "replace":
            compiler.query.clear_where()
        if change == "parameter":
            if joined:
                compiler.query.where.children[0].rhs.where.children[0].rhs = "new"
            else:
                compiler.query.where.children[0].rhs = "new"
        else:
            compiler.query.add_q(models.Q(pk=7))

    class Restricted(models.IntegerField):
        def get_placeholder(self, value, compiler, connection):
            adjust(compiler)
            return "%s"

        def get_placeholder_sql(self, value, compiler, connection):
            adjust(compiler)
            return "%s", (value,)

    class Item(models.Model):
        score = Restricted()
        title = models.CharField(max_length=20)
        parent = models.ForeignKey("self", on_delete=models.CASCADE, null=True)

        class Meta:
            app_label = "field_hook"

    def compiler():
        qs = Item.objects.filter(parent__title="old") if joined else Item.objects.filter(title="old")
        query = qs.query.chain(UpdateQuery)
        query.add_update_values({"score": 10})
        query.clear_select_clause()
        return query.get_compiler(connection=postgres)

    expected = compiler().as_sql()
    calls.clear()
    target = compiler()
    assert compile_statement(target) is None
    assert not calls
    assert compile_statement(target, extensions=True) == expected
    assert calls == [Item._meta.db_table]
    assert postgres.connection is None


@pytest.mark.parametrize("change", ["append", "replace", "remove", "lookup"])
@isolate_apps()
def test_update_placeholder_can_change_pending_assignments_and_add_custom_lookups(postgres, change):
    calls = []

    class IsNumber(models.Lookup):
        lookup_name = "is_number"

        def as_sql(self, compiler, connection):
            calls.append("lookup")
            return '"other" = %s', (self.rhs,)

    def adjust(compiler):
        calls.append("placeholder")
        query = compiler.query
        extra = (Item._meta.get_field("other"), None, 7)
        if change == "append":
            query.values.append(extra)
        elif change == "replace":
            query.values[-1] = extra
        elif change == "remove":
            query.values.pop()
        else:
            query.add_q(models.Q(other__is_number=5))

    class Restricted(models.IntegerField):
        def get_placeholder(self, value, compiler, connection):
            adjust(compiler)
            return "%s"

        def get_placeholder_sql(self, value, compiler, connection):
            adjust(compiler)
            return "%s", (value,)

    class Item(models.Model):
        score = Restricted()
        last = models.IntegerField()
        other = models.IntegerField()

        class Meta:
            app_label = "field_hook"

    Item._meta.get_field("other").register_lookup(IsNumber)

    def compiler():
        query = Item.objects.filter(pk=8).query.chain(UpdateQuery)
        query.add_update_values({"score": 4, "last": 9})
        return query.get_compiler(connection=postgres)

    expected = compiler().as_sql()
    expected_calls = calls.copy()
    calls.clear()
    assert compile_statement(compiler(), extensions=True) == expected
    assert calls == expected_calls
    assert postgres.connection is None


@pytest.mark.parametrize("mode", ["attach", "replace", "column"])
def test_insert_captures_placeholders_once_after_preparing_all_rows(postgres, mode):
    @isolate_apps()
    def run(native):
        calls = []

        def bind(value, *args):
            calls.append(("bind", value))
            return "(%s * 3)", (value,)

        def legacy(value, *args):
            return bind(value)[0]

        class Adjusted(models.IntegerField):
            def pre_save(self, obj, *, add):
                value = super().pre_save(obj, add)
                calls.append(("save", value))
                if mode == "attach":
                    self.get_placeholder_sql = bind
                    self.get_placeholder = legacy
                elif mode == "column":
                    self.column = "destination"
                return value

            if mode == "replace":

                def get_placeholder_sql(self, value, compiler, connection):
                    self.get_placeholder_sql = bind
                    calls.append(("original", value))
                    return "%s", (value,)

                def get_placeholder(self, value, compiler, connection):
                    self.get_placeholder = legacy
                    calls.append(("original", value))
                    return "%s"

        class Item(models.Model):
            score = Adjusted()

            class Meta:
                app_label = "field_hook"

        query = InsertQuery(Item)
        query.insert_values([Item._meta.get_field("score")], [Item(score=1), Item(score=2)])
        compiler = query.get_compiler(connection=postgres)
        statement = compile_statement(compiler, extensions=True) if native else compiler.as_sql()
        return statement, calls

    assert run(True) == run(False)


@pytest.mark.parametrize("change", ["column", "ignore", "upsert", "insert_returning", "update_returning"])
def test_write_uses_live_conflict_and_returning_columns(postgres, change):
    @isolate_apps()
    def run(native):
        calls = []

        def adjust(compiler):
            calls.append("placeholder")
            if change == "ignore":
                compiler.query.on_conflict = OnConflict.IGNORE
            elif change == "upsert":
                compiler.query.on_conflict = OnConflict.UPDATE
                compiler.query.update_fields = [other]
                compiler.query.unique_fields = [pk]
            elif change.endswith("_returning"):
                compiler.returning_fields = [other]

        class Adjusted(models.IntegerField):
            def pre_save(self, obj, *, add):
                if change == "column":
                    self.column = "destination"
                return super().pre_save(obj, add)

            def get_placeholder(self, value, compiler, connection):
                adjust(compiler)
                return "%s"

            def get_placeholder_sql(self, value, compiler, connection):
                adjust(compiler)
                return "%s", (value,)

        class Item(models.Model):
            score = Adjusted()
            other = models.IntegerField()

            class Meta:
                app_label = "field_hook"

        pk, score, other = Item._meta.local_fields
        if change == "update_returning":
            query = Item.objects.filter(pk=7).query.chain(UpdateQuery)
            query.add_update_values({"score": 4})
        else:
            query = InsertQuery(Item)
            if change == "column":
                query.on_conflict = OnConflict.UPDATE
                query.update_fields = [score]
                query.unique_fields = [pk]
            query.insert_values([pk, score, other], [Item(pk=7, score=4, other=2)])
        compiler = query.get_compiler(connection=postgres)
        if change == "column":
            compiler.returning_fields = [score]
        statement = compile_statement(compiler, extensions=True) if native else compiler.as_sql()
        return statement, calls, vars(compiler).get("returning_params")

    assert run(True) == run(False)
    assert postgres.connection is None


@pytest.mark.parametrize("write", ["insert", "update"])
@pytest.mark.parametrize("invalid", [False, True])
@isolate_apps()
def test_field_expression_unpacks_one_pair_and_preserves_lazy_parameters(postgres, write, invalid):
    calls = []

    class Fragment:
        def __init__(self, value):
            self.value = value

        def as_sql(self, compiler, connection):
            calls.append(("sql", self.value))

            def params():
                calls.append(("params", self.value))
                yield self.value
                yield 5

            return ("(%s + %s)", params(), "extra") if invalid else iter(("(%s + %s)", params()))

    class Adjusted(models.IntegerField):
        def get_db_prep_save(self, value, connection):
            calls.append(("prep", value))
            return Fragment(value)

    class Item(models.Model):
        first = Adjusted()
        score = models.IntegerField()
        second = Adjusted()

        class Meta:
            app_label = "field_hook"

    def compiler():
        if write == "insert":
            query = InsertQuery(Item)
            fields = [Item._meta.get_field(name) for name in ("first", "score", "second")]
            query.insert_values(fields, [Item(first=1, score=2, second=3), Item(first=4, score=5, second=6)])
        else:
            query = Item.objects.filter(pk=8).query.chain(UpdateQuery)
            query.add_update_values({"first": 1, "score": 2, "second": 3})
        return query.get_compiler(connection=postgres)

    def run(native):
        calls.clear()
        target = compiler()
        if invalid:
            with pytest.raises(ValueError) as error:
                compile_statement(target, extensions=True) if native else target.as_sql()
            return error.value.args, calls.copy()
        statement = compile_statement(target, extensions=True) if native else target.as_sql()
        return statement, calls.copy()

    assert run(True) == run(False)
    assert postgres.connection is None


@pytest.mark.skipif(django.VERSION < (6, 1), reason="Django added get_placeholder_sql() in 6.1.")
@isolate_apps()
def test_update_preparation_changes_column_before_placeholder(postgres):
    class Adjusted(models.IntegerField):
        def get_db_prep_save(self, value, connection):
            self.column = "prepared"
            return super().get_db_prep_save(value, connection)

        def get_placeholder_sql(self, value, compiler, connection):
            self.column = "after_binding"
            return "%s", (value,)

    class Item(models.Model):
        score = Adjusted()

        class Meta:
            app_label = "field_hook"

    query = Item.objects.filter(pk=1).query.chain(UpdateQuery)
    query.add_update_values({"score": 9})
    expected = query.clone().get_compiler(connection=postgres).as_sql()
    Item._meta.get_field("score").column = "score"
    assert compile_statement(query.get_compiler(connection=postgres), extensions=True) == expected
