"""PostgreSQL-specific function methods can override part of Func's SQL context."""

from __future__ import annotations

from datetime import date, timedelta

import django
import pytest
from django.contrib.postgres.aggregates import ArrayAgg
from django.db import NotSupportedError, models
from django.db.models import Case, Value, When
from django.db.models import functions as fn

from django_bolt import _orm_functions
from django_bolt._orm_resolved import compile_statement
from tests import test_orm_resolved_functions as functions
from tests.test_orm_differential import Item

postgres = functions.postgres
WRAPPED = "ABS(%(function)s(%(expressions)s))"


def assignments():
    branch = When(rank__lte=1, then=Value(5))
    branch.template = "WHEN %(condition)s THEN -(%(result)s)"
    choice = Case(branch, When(rank=2, then=Value(4)), default=Value(3))
    choice.case_joiner = " /* next */ "
    return {
        "choice": choice,
        "rounded": fn.Round("weight", 1, template=WRAPPED),
        "modulo": fn.Mod("weight", Value(2.0), template=WRAPPED),
        "logarithm": fn.Log(Value(2.0), "weight", template=WRAPPED),
        "index": fn.StrIndex(
            "label",
            Value("a"),
            function="INSTR",
            template="NULLIF(%(function)s(%(expressions)s), 0)",
        ),
        "pair": fn.ConcatPair(
            "label", Value("!"), template="ignored", arg_joiner="ignored", output_field=models.TextField()
        ),
        "sequence": fn.JSONArray("rank", Value(3), template="%(function)s(%(expressions)s)", arg_joiner=", "),
        "year": fn.ExtractYear(Value(date(2025, 1, 2)), function="ignored"),
        "day": fn.TruncDay(Value(date(2025, 1, 2)), is_dst=False),
    }


@pytest.mark.parametrize("version", [150000, 160000, 180000])
def test_function_overrides_across_postgres_versions(postgres, version):
    postgres.pg_version = version
    exprs = assignments()
    exprs.update(
        empty=fn.JSONArray(template="%(function)s(%(expressions)s)"),
        combined=fn.JSONArray(Value(1), Value(3), arg_joiner=" + "),
        hashed=fn.SHA256("label", template="ignored", function="ignored"),
    )
    functions.check(postgres, Item.objects.order_by().annotate(**exprs).values(*exprs))


@pytest.mark.skipif(django.VERSION < (6, 1), reason="UUID functions were added in Django 6.1.")
@pytest.mark.parametrize("version", [150000, 170000, 180000])
def test_uuid_name_selection_and_shift_with_templates(postgres, version):
    postgres.pg_version = version
    fmt = "CAST(%(function)s(%(expressions)s) AS TEXT)"
    expr = fn.UUID4(template=fmt)
    functions.check(postgres, Item.objects.annotate(token=expr).values("token"))
    shifted = fn.UUID7(timedelta(seconds=2), template=fmt)
    qs = Item.objects.annotate(token=shifted).values("token")
    if version < 180000:
        functions.check_error(postgres, qs.query, NotSupportedError)
    else:
        functions.check(postgres, qs)


@pytest.mark.parametrize(
    ("feature", "expression"),
    [
        ("supports_json_field", fn.JSONArray(Value(3))),
        ("has_json_object_function", fn.JSONObject(number=Value(3))),
    ],
)
def test_disabled_json_support_does_not_emit_sql(postgres, feature, expression):
    setattr(postgres.features, feature, False)
    query = Item.objects.annotate(val=expression).values("val").query
    functions.check_error(postgres, query, NotSupportedError)


@pytest.mark.parametrize(
    ("owner", "key", "value"),
    [
        (fn.Lower, "template", "REVERSE(%(function)s(%(expressions)s))"),
        (fn.Coalesce, "arg_joiner", " + "),
        (ArrayAgg, "template", "ARRAY_REMOVE(" + ArrayAgg.template + ", NULL)"),
        (models.OrderBy, "template", "%(expression)s DESC"),
        (models.RowRange, "frame_type", "RANGE"),
    ],
)
def test_changed_class_defaults_are_detected_even_at_first_registration(monkeypatch, owner, key, value):
    assert _orm_functions.standard_template(owner)
    with monkeypatch.context() as patch:
        patch.setattr(owner, key, value)
        assert not _orm_functions.standard_template(owner)
    assert _orm_functions.standard_template(owner)


@pytest.mark.parametrize("name", ["case_joiner", "template"])
def test_application_template_callbacks_never_run_in_a_preview(postgres, name):
    class Custom:
        def __mod__(self, other):
            raise AssertionError("application interpolation ran")

        def join(self, parts):
            raise AssertionError("application join ran")

    value = assignments()["choice"]
    setattr(value if name == "case_joiner" else value.cases[0], name, Custom())
    compiler = Item.objects.annotate(choice=value).values("choice").query.get_compiler(connection=postgres)
    assert compile_statement(compiler) is None
