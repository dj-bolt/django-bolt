"""Check compilation safety without opening a PostgreSQL connection."""

from __future__ import annotations

import sys
from functools import wraps

import psycopg
import pytest
from django.db import connection, models
from django.db.backends.postgresql.compiler import (
    SQLAggregateCompiler,
    SQLCompiler,
    SQLDeleteCompiler,
    SQLInsertCompiler,
    SQLUpdateCompiler,
)
from django.db.models.constants import OnConflict
from django.db.models.functions import Coalesce, Concat, Lower
from django.db.models.sql.compiler import PositionRef
from django.db.models.sql.query import Query
from django.db.models.sql.subqueries import AggregateQuery, DeleteQuery, InsertQuery, UpdateQuery
from django.test.utils import isolate_apps

from django_bolt import _orm_eligibility
from django_bolt._orm_eligibility import can_bind, can_compile, can_compile_query, safe_filters, safe_value
from tests.test_models import BlogPost, Tag, User, UserProfile


class CustomExpression(models.Func):
    def as_sql(self, *args, **kwargs):
        raise AssertionError("Eligibility must not compile expressions.")

    def get_source_expressions(self):
        raise AssertionError("Eligibility must not call application code.")


class CustomField(models.IntegerField):
    def get_col(self, *args, **kwargs):
        raise AssertionError("Eligibility must not read columns.")


class CustomModel(models.Model):
    value = CustomField()

    class Meta:
        app_label = "orm_eligibility"


class WithForeignKey(models.Model):
    related = models.ForeignKey(CustomModel, on_delete=models.CASCADE)

    class Meta:
        app_label = "orm_eligibility"


class Attachment(models.Model):
    document = models.FileField()
    picture = models.ImageField()

    class Meta:
        app_label = "orm_eligibility"


class OrderedItem(models.Model):
    tag = models.ForeignKey(Tag, on_delete=models.CASCADE)
    label = models.CharField(max_length=50)

    class Meta:
        app_label = "orm_eligibility"
        order_with_respect_to = "tag"


@pytest.fixture
def product():
    with isolate_apps("tests"):

        class Product(models.Model):
            name = models.CharField(max_length=50)
            price = models.IntegerField(null=True)
            rebate = models.GeneratedField(
                expression=Coalesce("price", 0) - 1, output_field=models.IntegerField(), db_persist=True
            )
            lower_name = models.GeneratedField(
                expression=Lower("name"), output_field=models.CharField(max_length=50), db_persist=True
            )

            class Meta:
                app_label = "tests"

        yield Product


def test_generated_columns_in_select_and_insert_returning(product):
    assert can_compile_query(product.objects.all().query)
    assert can_compile_query(product.objects.filter(rebate__gt=0).values("lower_name").query)
    fields = [product._meta.get_field(name) for name in ("name", "price")]
    query = InsertQuery(product)
    query.insert_values(fields, [product(name="Desk", price=10)])
    compiler = SQLInsertCompiler(query, connection, "default")
    compiler.returning_fields = product._meta.db_returning_fields
    assert [field.name for field in compiler.returning_fields] == ["id", "rebate", "lower_name"]
    assert can_compile(compiler)


def test_generated_output_must_be_a_standard_field_without_hooks(product, monkeypatch):
    class CustomOutput(models.IntegerField):
        def get_internal_type(self):
            raise AssertionError("Eligibility called the output field.")

    def hook(*args):
        raise AssertionError("Eligibility ran a field hook.")

    query = product.objects.all().query
    field = product._meta.get_field("rebate")
    assert can_compile_query(query)
    with monkeypatch.context() as patch:
        patch.setattr(field.output_field, "get_internal_type", hook)
        assert not can_compile_query(query)
    for output in (CustomOutput(), models.JSONField(encoder=hook), field):
        with monkeypatch.context() as patch:
            patch.setattr(field, "output_field", output)
            assert not can_compile_query(query)
    with monkeypatch.context() as patch:
        patch.setattr(product, "rebate", property(hook))
        assert not can_compile_query(query)
    col = field.cached_col
    assert can_compile_query(query)
    with monkeypatch.context() as patch:
        patch.setattr(col, "select_format", hook)
        assert not can_compile_query(query)
    with monkeypatch.context() as patch:
        patch.setattr(col, "output_field", CustomOutput())
        assert not can_compile_query(query)
    monkeypatch.setattr(col, "target", CustomOutput())
    assert not can_compile_query(query)


def test_read_file_columns_without_moving_file_saves_onto_the_loop():
    query = Attachment.objects.filter(document="report.pdf").query
    assert can_compile_query(query)
    update = query.chain(UpdateQuery)
    update.add_update_values({"document": "renamed.pdf"})
    assert can_compile_query(update)
    insert = InsertQuery(Attachment)
    insert.insert_values([Attachment._meta.get_field("document")], [Attachment(document="report.pdf")])
    assert not can_compile_query(insert)


def test_order_with_respect_to_uses_the_builtin_integer_column():
    assert can_compile_query(OrderedItem.objects.filter(tag_id=1).query)
    insert = InsertQuery(OrderedItem)
    item = OrderedItem(tag_id=1, label="record", _order=3)
    insert.insert_values([OrderedItem._meta.get_field("_order")], [item])
    assert can_compile_query(insert)


def test_extra_where_requires_ordinary_sql_and_parameters():
    query = Tag.objects.extra(where=["id > %s"], params=[1]).query
    assert can_compile_query(query)
    assert not can_compile_query(Tag.objects.extra(where=["id > %s"], params=[CustomExpression()]).query)
    assert not can_compile_query(Tag.objects.extra(where=[CustomExpression()]).query)
    # ExtraWhere interpolates fragments with str(). A query can compile more SQL there.
    assert not can_compile_query(Tag.objects.extra(where=[Tag.objects.all().query]).query)


def test_select_join_projection_and_summary():
    posts = BlogPost.objects.select_related("author").filter(author__name="Ada", pk__in=[1, 2])
    assert can_compile(SQLCompiler(posts.query, connection, "default"))
    grouped = posts.values("published").annotate(n=models.Count("pk")).order_by("-n")
    assert can_compile_query(grouped.query)
    summary = AggregateQuery(BlogPost, grouped.query)
    summary.annotations["total"] = models.Sum("n")
    assert can_compile(SQLAggregateCompiler(summary, connection, "default"))
    grouped.query.annotations["n"] = models.Sum(CustomExpression("title"))
    assert not can_compile(SQLAggregateCompiler(summary, connection, "default"))


def test_builtin_expressions_and_query_combinations():
    posts = BlogPost.objects.filter(models.Q(author__name="Bob") | models.Q(published=True))
    titles = posts.annotate(normalized=Lower("title")).values("normalized").order_by("normalized")
    assert can_compile_query(titles.query)
    assert can_compile_query(posts.union(BlogPost.objects.none()).query)
    assert safe_value((models.Q(pk__in=[3, 4]), {"price": models.F("n") + 1}))


@pytest.mark.parametrize("field", [models.CharField, models.IntegerField, models.FloatField, models.DecimalField])
def test_expression_converter_cache_is_safe_only_for_django(field):
    value = models.Value(1, output_field=field())
    assert safe_value(value)
    converter = value.convert_value
    assert safe_value(value)

    @wraps(converter)
    def custom(*args):
        raise AssertionError("Eligibility called a converter.")

    value.convert_value = custom
    assert not safe_value(value)


def test_update_and_delete():
    source = BlogPost.objects.filter(author__name="Ada").query
    update = source.chain(UpdateQuery)
    update.add_update_values({"title": Concat("title", models.Value("!"))})
    assert can_compile(SQLUpdateCompiler(update, connection, "default"))
    assert can_compile(SQLDeleteCompiler(source.chain(DeleteQuery), connection, "default"))
    update.related_updates[Tag] = []
    assert not can_compile_query(update)
    update.related_updates.clear()
    update.values[0] = (BlogPost._meta.get_field("title"), BlogPost, CustomExpression("title"))
    assert not can_compile_query(update)


def test_insert_requires_loaded_plain_values_and_standard_descriptors(monkeypatch):
    obj = Tag(name="one")
    name = Tag._meta.get_field("name")
    query = InsertQuery(Tag)
    query.insert_values([name], [obj])
    compiler = SQLInsertCompiler(query, connection, "default")
    compiler.returning_fields = [Tag._meta.pk]
    assert can_compile(compiler)
    del obj.__dict__["name"]
    assert not can_compile(compiler)
    obj.name = CustomExpression("name")
    assert not can_compile(compiler)
    obj.name = "two"

    def hook(*args, **kwargs):
        raise AssertionError("Eligibility called an insert hook.")

    with monkeypatch.context() as patch:
        patch.setattr(name, "pre_save", hook)
        assert not can_compile(compiler)
    monkeypatch.setattr(Tag, "name", property(hook))
    assert not can_compile(compiler)


def test_reject_custom_field_and_related_field():
    assert not can_compile_query(CustomModel.objects.all().query)
    assert not can_compile_query(WithForeignKey.objects.select_related("related").query)
    query = WithForeignKey.objects.all().query
    query.select_related = True
    assert not can_compile_query(query)


def test_resolved_projection_avoids_unused_custom_columns():
    projected = CustomModel.objects.values_list("pk", "pk").annotate(n=models.Count("pk"))
    assert can_compile_query(projected.query)
    assert can_compile_query(projected.order_by("pk").query)
    assert not can_compile_query(projected.order_by("value").query)
    assert not can_compile_query(projected.order_by(Lower("value")).query)
    assert not can_compile_query(projected.distinct("value").query)
    projected.query.select = (models.expressions.Col("t", CustomModel._meta.get_field("value")),)
    assert not can_compile_query(projected.query)


@pytest.mark.parametrize("exclusion", list(models.WindowFrameExclusion))
def test_window_exclusion_is_a_compiler_option_only(exclusion):
    window = models.Window(
        models.Count("pk"),
        order_by=models.F("name").asc(),
        frame=models.RowRange(start=-1, end=1, exclusion=exclusion),
    )
    assert can_compile_query(Tag.objects.annotate(total=window).query)
    assert not can_bind((exclusion,), psycopg)
    assert not can_bind((OnConflict.IGNORE,), psycopg)


def test_reject_instance_hooks_and_subclasses(monkeypatch):
    class CustomQuery(Query):
        def get_meta(self):
            raise AssertionError("Custom query method called.")

    class CustomCompiler(SQLCompiler):
        pass

    assert not can_compile_query(CustomQuery(Tag))
    query = Tag.objects.filter(name="test").query
    assert not can_compile(CustomCompiler(query, connection, "default"))
    compiler = SQLCompiler(query, connection, "default")
    assert can_compile(compiler)
    with monkeypatch.context() as patch:
        patch.setattr(compiler, "compile", lambda _node: ("", ()))
        assert not can_compile(compiler)
    monkeypatch.setattr(query.where.children[0], "as_postgresql", lambda: None, raising=False)
    assert not can_compile(compiler)


def test_unknown_value_must_not_execute_user_code():
    class CustomList(list):
        def __iter__(self):
            raise AssertionError("Eligibility iterated an unknown list.")

    class CustomValue:
        def __getattribute__(self, name):
            raise AssertionError("Eligibility read an unknown attribute.")

    assert not safe_value(CustomValue())
    assert not safe_value(models.Q(id__in=CustomList([1])))
    assert not safe_value(models.Value([CustomValue()]))


@pytest.mark.parametrize("query_type", [Query, DeleteQuery, UpdateQuery])
def test_locks_stay_on_the_owning_connection(query_type):
    query = query_type(Tag)
    query.select_for_update = True
    assert not can_compile_query(query)


@pytest.mark.parametrize("direction", ["asc", "desc", None])
def test_related_ordering_checks_the_path_and_live_hooks(monkeypatch, direction):
    ref = models.F("author__name")
    order = getattr(ref, direction)(nulls_last=True) if direction else ref
    query = BlogPost.objects.order_by(order).query
    assert can_compile_query(query)
    hash(order)  # Django caches expression identity after comparing query shapes.
    assert can_compile_query(query)

    def hook(*args, **kwargs):
        raise AssertionError("The ordering check called an expression hook.")

    with monkeypatch.context() as patch:
        patch.setattr(models.F, "resolve_expression", hook)
        assert not can_compile_query(query)
    with monkeypatch.context() as patch:
        patch.setattr(ref, "resolve_expression", hook)
        assert not can_compile_query(query)
    with monkeypatch.context() as patch:
        patch.setattr(models.F, "name", property(hook), raising=False)
        assert not can_compile_query(query)
    assert not can_compile_query(BlogPost.objects.order_by(models.F("author__name__custom")).query)
    assert not can_compile_query(WithForeignKey.objects.order_by(models.F("related__value")).query)
    assert not safe_value(ref)


def test_unresolved_ordering_cannot_call_custom_transform():
    class CustomTransform(models.Transform):
        lookup_name = "custom"

        def as_sql(self, compiler, connection):
            raise AssertionError("Only Django may call this method.")

    field = Tag._meta.get_field("name")
    field.register_lookup(CustomTransform)
    try:
        assert not can_compile_query(Tag.objects.order_by("name__custom").query)
        assert not can_compile_query(Tag.objects.order_by(models.F("name__custom").asc()).query)
    finally:
        field._unregister_lookup(CustomTransform)


@pytest.mark.parametrize("target", ["instance", "query", "compiler", "field", "column", "predicate", "ordering"])
def test_compile_checks_do_not_invoke_custom_dictionaries(monkeypatch, target):
    class CustomDict(dict):
        def hook(self, *args):
            raise AssertionError("Eligibility called a custom dictionary.")

        __contains__ = __getitem__ = get = items = hook

    obj = Tag(name="one")
    field = Tag._meta.get_field("name")
    query = InsertQuery(Tag)
    query.insert_values([field], [obj])
    compiler = SQLInsertCompiler(query, connection, "default")
    predicate = models.Q(name="one")
    order = models.F("author__name").desc()
    select = BlogPost.objects.order_by(order).query
    assert can_compile(compiler)
    assert safe_filters(Tag, (predicate,), {})
    value = {
        "instance": obj,
        "query": query,
        "compiler": compiler,
        "field": field,
        "column": field.cached_col,
        "predicate": predicate,
        "ordering": order,
    }[target]
    monkeypatch.setattr(value, "__dict__", CustomDict(vars(value)))
    if target == "predicate":
        assert not safe_filters(Tag, (predicate,), {})
    elif target == "ordering":
        assert not can_compile_query(select)
    else:
        assert not can_compile(compiler)


def test_insert_rejects_replaced_class_hook(monkeypatch):
    obj = Tag(name="one")
    name = Tag._meta.get_field("name")
    query = InsertQuery(Tag)
    query.insert_values([name], [obj])
    compiler = SQLInsertCompiler(query, connection, "default")

    def hook(*args, **kwargs):
        raise AssertionError("Eligibility called a class hook.")

    monkeypatch.setattr(models.CharField, "pre_save", hook)
    assert not can_compile(compiler)


def test_custom_mutation_container_is_not_iterated():
    class CustomTriple(tuple):
        def __iter__(self):
            raise AssertionError("Unexpected iteration.")

    query = UpdateQuery(Tag)
    query.values.append(CustomTriple([Tag._meta.get_field("name"), Tag, "new"]))
    assert not can_compile_query(query)


def test_filter_arguments_respect_registered_lookups():
    class CustomExact(models.Lookup):
        lookup_name = "exact"

        def __init__(self, *args, **kwargs):
            raise AssertionError("Eligibility instantiated a lookup.")

    assert safe_filters(Tag, (), {"pk": 3})
    assert safe_filters(BlogPost, (models.Q(title__icontains="bolt") | models.Q(author__name="Ada"),), {})
    field = Tag._meta.get_field("name")
    field.register_lookup(CustomExact)
    try:
        assert not safe_filters(Tag, (), {"name": "old"})
        assert not safe_filters(Tag, (models.Q(name__exact="old"),), {})
        assert safe_filters(Tag, (), {"name__in": ["old", "new"]})
    finally:
        field._unregister_lookup(CustomExact)


class Composite(models.Model):
    pk = models.CompositePrimaryKey("tenant", "number")
    tenant = models.IntegerField()
    number = models.IntegerField()

    class Meta:
        app_label = "orm_eligibility"


class ParentTag(models.Model):
    name = models.CharField(max_length=32)

    class Meta:
        app_label = "orm_eligibility"


class ChildTag(ParentTag):
    sequence = models.PositiveIntegerField()

    class Meta:
        app_label = "orm_eligibility"


class CustomPrimaryKey(models.Model):
    key = CustomField(primary_key=True)

    class Meta:
        app_label = "orm_eligibility"


class RelatedToCustomKey(models.Model):
    target = models.ForeignKey(CustomPrimaryKey, on_delete=models.CASCADE)

    class Meta:
        app_label = "orm_eligibility"


def test_composite_pk_and_parent_fields():
    query = Composite.objects.filter(pk__in=[(1, 2), (3, 4)]).query
    assert isinstance(Composite._meta.pk.cached_col, models.expressions.ColPairs)
    assert can_compile_query(query)
    assert can_compile_query(ChildTag.objects.filter(name="test").query)
    assert not can_compile_query(RelatedToCustomKey.objects.all().query)


def test_reject_replaced_column_hooks_and_descriptors(monkeypatch):
    query = Tag.objects.all().query
    field = Tag._meta.get_field("name")

    def hook(*args, **kwargs):
        raise AssertionError("Eligibility called an application hook.")

    with monkeypatch.context() as patch:
        patch.setattr(field, "from_db_value", hook, raising=False)
        assert not can_compile_query(query)
    monkeypatch.setattr(Tag, "name", property(hook))
    assert not can_compile_query(query)


@pytest.mark.parametrize("name", ["get_lookup", "get_lookups", "get_class_lookups"])
def test_lookup_check_does_not_call_replaced_hook(monkeypatch, name):
    def hook(*args, **kwargs):
        raise AssertionError("Eligibility called an application hook.")

    monkeypatch.setattr(models.CharField, name, hook)
    assert not safe_filters(Tag, (), {"name": "cached"})


class RecursiveModel(models.Model):
    parent = models.ForeignKey("self", on_delete=models.CASCADE)

    class Meta:
        app_label = "orm_eligibility"


def test_repeated_relations_terminate():
    query = RecursiveModel.objects.all().query
    query.select_related = True
    assert can_compile_query(query)
    assert can_compile_query(RecursiveModel.objects.select_related("parent__parent").query)


class GrandchildTag(models.Model):
    parent = models.ForeignKey(ChildTag, on_delete=models.CASCADE)
    alias = models.ForeignKey(Tag, to_field="name", on_delete=models.CASCADE)

    class Meta:
        app_label = "orm_eligibility"


class CompositeReference(models.Model):
    tenant = models.IntegerField()
    number = models.IntegerField()
    target = models.ForeignObject(
        Composite,
        on_delete=models.CASCADE,
        from_fields=("tenant", "number"),
        to_fields=("tenant", "number"),
    )

    class Meta:
        app_label = "orm_eligibility"


def test_nested_and_alternate_foreign_keys(monkeypatch):
    assert can_compile_query(GrandchildTag.objects.filter(parent=1, alias="tag").query)
    assert can_compile_query(GrandchildTag.objects.select_related("parent", "alias").query)
    recursive = RecursiveModel._meta.get_field("parent")
    monkeypatch.setattr(recursive, "to_fields", ["parent"])
    assert not can_compile_query(RecursiveModel.objects.all().query)


def test_foreign_object_checks_both_sides(monkeypatch):
    query = CompositeReference.objects.select_related("target").query
    assert can_compile_query(query)

    def hook(*args, **kwargs):
        raise AssertionError("Eligibility called a remote field hook.")

    monkeypatch.setattr(Composite._meta.get_field("number"), "get_col", hook)
    assert not can_compile_query(CompositeReference.objects.all().query)


def test_implicit_related_ordering_checks_nested_models(monkeypatch):
    monkeypatch.setattr(ChildTag._meta, "ordering", ["parenttag_ptr"])
    monkeypatch.setattr(ParentTag._meta, "ordering", ["name"])
    query = GrandchildTag.objects.order_by("parent").query
    assert can_compile_query(query)
    monkeypatch.setattr(ParentTag._meta, "ordering", [CustomExpression("name")])
    assert not can_compile_query(query)
    assert not can_compile_query(GrandchildTag.objects.order_by("parent__parenttag_ptr").query)
    assert can_compile_query(GrandchildTag.objects.order_by("parent_id").query)
    query = GrandchildTag.objects.all().query
    query.extra_order_by = ("parent",)
    assert not can_compile_query(query)


def test_explicit_order_suppresses_default_expressions(monkeypatch):
    monkeypatch.setattr(Tag._meta, "ordering", [CustomExpression("name")])
    assert not can_compile_query(Tag.objects.all().query)
    assert can_compile_query(Tag.objects.order_by().query)
    assert can_compile_query(Tag.objects.order_by("name").query)


@pytest.mark.parametrize(
    ("owner", "name"),
    [
        (models.Expression, "as_postgresql"),
        (models.expressions.Col, "as_postgresql"),
        (Lower, "as_sql"),
        (SQLCompiler, "as_sql"),
        (Query, "base_table"),
        (Query, "extra_select"),
    ],
)
def test_reject_sql_overrides_without_binding_descriptors(monkeypatch, owner, name):
    class ApplicationHook:
        def __get__(self, instance, cls):
            raise AssertionError("Eligibility bound an application method.")

    query = Tag.objects.annotate(lower=Lower("name")).query
    assert can_compile_query(query)
    monkeypatch.setattr(owner, name, ApplicationHook(), raising=False)
    assert not can_compile_query(query)


@pytest.mark.parametrize("lookup", [models.lookups.Exact, models.lookups.IsNull])
def test_unresolved_filter_rejects_lookup_sql_overrides(monkeypatch, lookup):
    def hook(*args, **kwargs):
        raise AssertionError("Eligibility called application SQL.")

    assert safe_filters(Tag, (), {"name": None})
    monkeypatch.setattr(lookup, "as_postgresql", hook, raising=False)
    assert not safe_filters(Tag, (), {"name": None})


def test_binding_treats_only_exact_psycopg_numbers_as_scalars():
    numeric = psycopg.types.numeric
    numbers = (numeric.Int2(1), numeric.Int4(2), numeric.Int8(3), numeric.Float4(4), numeric.Float8(5))
    walked = []

    def observe(frame, event, arg):
        if event == "call" and frame.f_code is safe_value.__code__:
            walked.append(frame.f_locals["value"])

    previous = sys.getprofile()
    sys.setprofile(observe)
    try:
        assert can_bind(numbers, psycopg)
    finally:
        sys.setprofile(previous)
    assert walked == []

    class ApplicationInt(numeric.Int4):
        def __int__(self):
            raise AssertionError("Binding eligibility must not convert application values.")

    assert not can_bind((ApplicationInt(3),), psycopg)
    assert not can_bind(([ApplicationInt(3)],), psycopg)


def test_binding_checks_typed_postgres_arrays_recursively():
    numeric = psycopg.types.numeric
    # PostgreSQL's bulk compiler transposes rows for UNNEST.
    columns = ([numeric.Int2(1)], [numeric.Int4(2)], [numeric.Int8(3)])
    assert can_bind(columns, psycopg)
    payload = psycopg.types.json.Jsonb({"x": 1})
    assert can_bind(([[payload]],), psycopg)
    payload.dumps = lambda _value: "custom"
    assert not can_bind(([[payload]],), psycopg)


def test_reverse_one_to_one_selection_verifies_each_related_field(monkeypatch):
    forward = UserProfile._meta.get_field("user")
    query = User.objects.select_related("profile__user").query
    assert can_compile_query(query)
    assert not can_compile_query(User.objects.select_related("not_a_relation").query)
    assert not can_compile_query(User.objects.select_related("profile__missing").query)
    assert not can_compile_query(UserProfile.objects.select_related("user_id").query)

    def hook(*args, **kwargs):
        raise AssertionError("Eligibility called a relation hook.")

    for owner, name in (
        (UserProfile._meta.get_field("bio"), "select_format"),
        (forward, "related_query_name"),
        (forward.remote_field, "get_extra_restriction"),
        (type(forward.remote_field), "get_joining_fields"),
    ):
        with monkeypatch.context() as patch:
            patch.setattr(owner, name, hook)
            assert not can_compile_query(query)
    with monkeypatch.context() as patch:
        patch.setattr(User, "profile", property(hook))
        assert not can_compile_query(query)


@isolate_apps("tests")
def test_inherited_columns_do_not_depend_on_a_warm_model_cache(monkeypatch):
    class Book(models.Model):
        editor = models.ForeignKey(Tag, on_delete=models.CASCADE)

        class Meta:
            app_label = "tests"

    class Edition(Book):
        class Meta:
            app_label = "tests"

    class View(Book):
        class Meta:
            app_label = "tests"
            proxy = True

    for cls in (Edition, View):
        related = cls.objects.select_related("editor").query
        ordered = cls.objects.order_by("editor__name").query
        monkeypatch.delitem(vars(cls._meta), "_forward_fields_map", raising=False)
        assert can_compile_query(related)
        assert can_compile_query(ordered)
        assert "_forward_fields_map" not in vars(cls._meta)
        with monkeypatch.context() as patch:
            patch.setattr(Tag._meta.get_field("name"), "get_col", lambda *_: None)
            assert not can_compile_query(related)
            assert not can_compile_query(ordered)


def test_order_by_extra_alias_checks_raw_sql_hooks_and_arguments(monkeypatch):
    rows = Tag.objects.extra(select={"ordinal": "%s"}, select_params=[1])
    query = rows.order_by("ordinal").query
    assert can_compile_query(query)
    assert can_compile_query(rows.values("name").extra(order_by=["-ordinal"]).query)
    assert not can_compile_query(rows.extra(order_by=["ordinal__custom"]).query)
    assert not can_compile_query(rows.distinct("ordinal").query)
    assert not can_compile_query(rows.extra(select={"bad": "%s"}, select_params=[CustomExpression()]).query)

    def hook(*args, **kwargs):
        raise AssertionError("Eligibility called an SQL hook.")

    for cls in (models.expressions.RawSQL, models.expressions.Ref, PositionRef):
        with monkeypatch.context() as patch:
            patch.setattr(cls, "as_postgresql", hook, raising=False)
            assert not can_compile_query(query)


def test_qualified_extra_ordering_accepts_local_columns_only():
    rows = Tag.objects.all()
    column = Tag._meta.db_table + ".name"
    assert can_compile_query(rows.extra(order_by=[column]).query)
    assert can_compile_query(rows.extra(order_by=["-" + column]).query)
    for raw in (column + "__transform", "other.name", "other.missing", column + " + 1"):
        assert not can_compile_query(rows.extra(order_by=[raw]).query)


@pytest.mark.parametrize("changed", [None, "descriptor_class", "attname"])
def test_scalar_field_checks_live_attributes_once_in_order(product, monkeypatch, changed):
    query = product.objects.all().query
    assert can_compile_query(query, sql_only=True)
    events = []
    expected = models.CharField.descriptor_class

    class DescriptorClass:
        def __get__(self, instance, owner):
            events.append("descriptor_class")
            return object if changed == "descriptor_class" else expected

    def attname(field):
        events.append("attname")
        return "missing" if changed == "attname" else vars(field)["attname"]

    monkeypatch.setattr(models.CharField, "descriptor_class", DescriptorClass())
    monkeypatch.setattr(models.CharField, "attname", property(attname), raising=False)
    assert can_compile_query(query, sql_only=True) is (changed is None)
    assert events == ["descriptor_class", "attname"]


@isolate_apps("tests")
def test_scalar_fields_resume_after_special_fields_without_widening_permissions(monkeypatch):
    class Mixed(models.Model):
        first = models.CharField(max_length=16)
        payload = models.JSONField()
        last = models.IntegerField()

        class Meta:
            app_label = "tests"

    first, payload, last = (Mixed._meta.get_field(name) for name in ("first", "payload", "last"))
    seen = set()
    assert _orm_eligibility._model(Mixed, False, seen, sql_only=True)
    assert {id(first), id(last)} <= seen
    assert id(payload) not in seen

    # Stop at the first failure. A later scalar must not be pre-approved.
    with monkeypatch.context() as patch:
        patch.setattr(payload.cached_col, "as_sql", object())
        seen.clear()
        assert not _orm_eligibility._model(Mixed, False, seen, sql_only=True)
        assert id(first) in seen
        assert id(last) not in seen

    monkeypatch.setattr(last.cached_col, "as_sql", object())
    seen.clear()
    assert not _orm_eligibility._model(Mixed, False, seen, sql_only=True)
    assert id(last) not in seen


def test_cached_column_with_unknown_metaclass_is_not_compared(product, monkeypatch):
    class ForeignType(type):
        def __eq__(cls, other):
            raise AssertionError("compared a custom column class")

    class Foreign(metaclass=ForeignType):
        pass

    field = product._meta.pk
    monkeypatch.setattr(field, "cached_col", Foreign())
    assert not _orm_eligibility._field(field)
    assert not _orm_eligibility._model(product, False, set(), sql_only=True)
