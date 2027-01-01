"""A custom value converter may remain dormant during SQL generation."""

from __future__ import annotations

from uuid import UUID

import pytest
from django.db import models
from django.db.backends.postgresql.base import DatabaseWrapper
from django.db.models.sql import InsertQuery, UpdateQuery

from django_bolt import _orm_native, _orm_resolved
from django_bolt._orm_eligibility import can_compile, can_compile_query


def forbidden(*args, **kwargs):
    raise AssertionError("The compiler called application code.")


class ConvertedText(models.TextField):
    get_prep_value = forbidden
    from_db_value = forbidden


class Seasonal(models.Model):
    year = models.PositiveSmallIntegerField()
    detail = ConvertedText(null=True)

    class Meta:
        app_label = "resolved_metadata"


class Reference(models.Model):
    season = models.ForeignKey(Seasonal, on_delete=models.CASCADE)

    class Meta:
        app_label = "resolved_metadata"


@pytest.fixture
def postgres(monkeypatch):
    monkeypatch.setattr(_orm_native, "enabled", True)
    return DatabaseWrapper({"OPTIONS": {}})


def test_implicit_columns_can_be_rendered_without_loading_application_values(postgres):
    for qs in (
        Seasonal.objects.filter(year__lt=2000),
        Seasonal.objects.filter(year=2001).order_by("-year"),
        Seasonal.objects.filter(year=2002).defer("detail"),
        Reference.objects.select_related("season").filter(season__year=2003),
    ):
        query = qs.query
        assert not can_compile_query(query)
        expected = query.clone().get_compiler(connection=postgres).as_sql()
        compiler = query.clone().get_compiler(connection=postgres)
        assert can_compile(compiler)
        assert _orm_resolved.compile_statement(compiler) == expected


def test_column_permission_does_not_extend_to_expressions_or_parameters(postgres):
    # A plain projection needs only the column name. Its converter remains
    # dormant, and full row processing still belongs to the owning thread.
    projection = Seasonal.objects.values("detail").query
    assert not can_compile_query(projection)
    compiler = projection.get_compiler(connection=postgres)
    assert can_compile(compiler)
    assert _orm_resolved.compile_statement(compiler) == projection.clone().get_compiler(connection=postgres).as_sql()

    for qs in (
        Seasonal.objects.filter(detail__isnull=False),
        Seasonal.objects.order_by("detail"),
        Seasonal.objects.distinct("detail"),
        Seasonal.objects.annotate(label=models.F("detail")),
        Reference.objects.select_related("season").filter(season__detail__isnull=False),
    ):
        compiler = qs.query.get_compiler(connection=postgres)
        assert not can_compile(compiler)
        assert _orm_resolved.compile_statement(compiler) is None

    insert = InsertQuery(Seasonal)
    insert.insert_values([Seasonal._meta.get_field("detail")], [Seasonal(detail="raw")])
    update = Seasonal.objects.filter(year=2020).query.chain(UpdateQuery)
    update.add_update_values({"detail": "raw"})
    for query in (insert, update):
        compiler = query.get_compiler(connection=postgres)
        assert not can_compile(compiler)
        assert _orm_resolved.compile_statement(compiler) is None


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("get_col", forbidden),
        ("cached_col", property(forbidden)),
        ("select_format", forbidden),
        ("__getattribute__", forbidden),
        ("__hash__", forbidden),
        ("__eq__", forbidden),
        ("column", property(forbidden)),
        ("model", property(forbidden)),
        ("name", property(forbidden)),
        ("attname", property(forbidden)),
        ("__dict__", property(forbidden)),
    ],
)
def test_implicit_column_rechecks_class_hooks(postgres, monkeypatch, key, value):
    compiler = Seasonal.objects.filter(year=2000).query.get_compiler(connection=postgres)
    assert _orm_resolved.compile_statement(compiler) is not None
    with monkeypatch.context() as patch:
        if key == "__dict__":

            class DescriptorField(ConvertedText):
                __dict__ = property(forbidden)

            patch.setattr(Seasonal._meta.get_field("detail"), "__class__", DescriptorField)
        else:
            patch.setattr(ConvertedText, key, value, raising=False)
        assert not can_compile(compiler)
        assert _orm_resolved.compile_statement(compiler) is None
    assert can_compile(compiler)


def test_implicit_column_rechecks_instance_and_cached_column(postgres, monkeypatch):
    compiler = Seasonal.objects.all().query.get_compiler(connection=postgres)
    field = Seasonal._meta.get_field("detail")
    assert _orm_resolved.compile_statement(compiler) is not None
    for owner, key, value in (
        (field, "get_col", forbidden),
        (field, "select_format", forbidden),
        (field, "cached_col", None),
        (field.cached_col, "target", Seasonal._meta.pk),
        (field.cached_col, "output_field", Seasonal._meta.pk),
        (field.cached_col, "as_postgresql", forbidden),
        (field.cached_col, "alias", "another_table"),
        (Seasonal, "detail", property(forbidden)),
    ):
        with monkeypatch.context() as patch:
            patch.setattr(owner, key, value, raising=False)
            assert not can_compile(compiler)
            assert _orm_resolved.compile_statement(compiler) is None
        assert can_compile(compiler)


class Owner(models.Model):
    token = models.UUIDField(unique=True)
    code = models.CharField(max_length=8, unique=True)

    class Meta:
        app_label = "resolved_metadata"


class Entry(models.Model):
    owner = models.ForeignKey(Owner, on_delete=models.CASCADE)
    token = models.OneToOneField(Owner, on_delete=models.CASCADE, to_field="token", related_name="+")
    code = models.ForeignKey(Owner, on_delete=models.CASCADE, to_field="code", related_name="+")

    class Meta:
        app_label = "resolved_metadata"


class ProxyEntry(Entry):
    class Meta:
        app_label = "resolved_metadata"
        proxy = True
        ordering = (models.F("owner").asc(nulls_first=True),)


@pytest.mark.parametrize("field", ["owner", "code", "token"])
@pytest.mark.parametrize("model", [Entry, ProxyEntry])
def test_update_with_loaded_foreign_key(postgres, field, model):

    owner = Owner(pk=3, code="blue", token=UUID(int=123))
    query = model.objects.filter(pk=2).query.chain(UpdateQuery)
    query.add_update_values({field: owner})
    for _ in range(2):
        expected = query.clone().get_compiler(connection=postgres).as_sql()
        result = _orm_resolved.compile_statement(query.clone().get_compiler(connection=postgres))
        assert result == expected
        assert repr(result) == repr(expected)
        assert query.values[0][2] is owner
        owner.pk, owner.code, owner.token = 4, "red", UUID(int=124)
    assert postgres.connection is None


@pytest.mark.parametrize(
    "change",
    ["model", "instance", "base", "remote", "descriptor", "deferred", "unsaved", "get_field", "field_name"],
)
def test_model_assignment_preserves_deferred_keys_and_overrides(postgres, monkeypatch, change):
    owner = Owner(pk=1, code="blue")
    query = Entry.objects.filter(pk=2).query.chain(UpdateQuery)
    query.add_update_values({"code": owner})
    compiler = query.get_compiler(connection=postgres)
    remote = Entry._meta.get_field("code").remote_field
    assert _orm_resolved.compile_statement(compiler) is not None
    if change == "deferred":
        del owner.code
    elif change == "unsaved":
        owner.pk = None
    elif change == "descriptor":
        monkeypatch.setattr(Owner, "code", property(forbidden))
    elif change == "get_field":
        monkeypatch.setattr(Owner._meta, "get_field", forbidden)
    elif change == "field_name":
        monkeypatch.setattr(remote, "field_name", "token")
    elif change == "remote":
        monkeypatch.setattr(remote, "get_related_field", forbidden)
    else:
        target = {"model": Owner, "instance": owner, "base": models.Model}[change]
        monkeypatch.setattr(target, "prepare_database_save", forbidden)
    assert not can_compile(compiler)
    assert _orm_resolved.compile_statement(compiler) is None
    assert postgres.connection is None


def test_worker_select_reuses_checked_converter_columns(postgres):
    for qs, direct in (
        (Seasonal.objects.values("detail"), True),
        (Seasonal.objects.filter(detail__isnull=False, pk=2), False),
        (Seasonal.objects.values("detail").order_by("detail"), False),
        (Seasonal.objects.annotate(m=models.Max("detail")).values("m"), False),
    ):
        query = qs.query
        compiler = query.get_compiler(connection=postgres)
        expected = query.clone().get_compiler(connection=postgres).as_sql()
        assert _orm_resolved.compile_statement(compiler) == (expected if direct else None)
        assert _orm_resolved.compile_statement(compiler, extensions=True) == expected
        expected_select = query.clone().get_compiler(connection=postgres)
        expected_select.as_sql()
        assert compiler.select == expected_select.select
        assert compiler.annotation_col_map == expected_select.annotation_col_map
        assert compiler.klass_info == expected_select.klass_info
    assert postgres.connection is None


def test_converter_constructor_is_dormant_for_columns_only(postgres, monkeypatch):
    class Money(models.DecimalField):
        def __init__(self):
            super().__init__(max_digits=10, decimal_places=2)

        from_db_value = forbidden

    class Wallet(models.Model):
        amount = Money()

        class Meta:
            app_label = "resolved_metadata"

    # A caller can replace a constructor after models have been installed.
    monkeypatch.setattr(Money, "__init__", forbidden)
    for qs, worker in ((Wallet.objects.all(), False), (Wallet.objects.values("amount"), True)):
        query = qs.query
        expected = query.clone().get_compiler(connection=postgres).as_sql()
        assert _orm_resolved.compile_statement(query.get_compiler(connection=postgres), extensions=worker) == expected
    query = Wallet.objects.values("amount").query
    field = Wallet._meta.get_field("amount")
    monkeypatch.setattr(field, "select_format", forbidden)
    assert _orm_resolved.compile_statement(query.get_compiler(connection=postgres), extensions=True) is None


def test_serialization_hooks_do_not_change_column_sql(postgres, monkeypatch):
    value = object()
    calls = []

    def adapt(self, value, connection):
        calls.append(value)
        return "stored"

    monkeypatch.setattr(ConvertedText, "value_to_string", forbidden)
    monkeypatch.setattr(ConvertedText, "deconstruct", forbidden)
    monkeypatch.setattr(ConvertedText, "get_db_prep_save", adapt)
    query = Seasonal.objects.all().query
    expected = query.clone().get_compiler(connection=postgres).as_sql()
    assert _orm_resolved.compile_statement(query.get_compiler(connection=postgres)) == expected

    insert = InsertQuery(Seasonal)
    insert.insert_values([Seasonal._meta.get_field("detail")], [Seasonal(detail=value)])
    expected = insert.clone().get_compiler(connection=postgres).as_sql()
    assert calls == [value]
    calls.clear()
    compiler = insert.get_compiler(connection=postgres)
    assert _orm_resolved.compile_statement(compiler) is None
    assert not calls
    assert _orm_resolved.compile_statement(compiler, extensions=True) == expected
    assert calls == [value]

    monkeypatch.setattr(ConvertedText, "deconstruct", property(forbidden))
    assert _orm_resolved.compile_statement(query.get_compiler(connection=postgres)) is None


def test_parameterized_converter_lookup_never_uses_projection_permission(postgres):
    class Private(models.CharField):
        get_db_prep_value = forbidden

    class Label(models.Model):
        name = Private(max_length=12)

        class Meta:
            app_label = "resolved_metadata"

    qs = Label.objects.values("name").filter(name="private")
    assert qs.query.where.children[0].lhs is qs.query.select[0]
    compiler = qs.query.get_compiler(connection=postgres)
    assert _orm_resolved.compile_statement(compiler, extensions=True) is None


@pytest.mark.asyncio
async def test_worker_column_extension_declines_on_a_running_loop(postgres):
    query = Seasonal.objects.filter(detail__isnull=False).values("detail").query
    compiler = query.get_compiler(connection=postgres)
    assert _orm_resolved.compile_statement(compiler, extensions=True) is None
