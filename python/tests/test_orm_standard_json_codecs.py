"""Explicit standard codecs preserve JSONField parameters and worker conversion."""

from __future__ import annotations

import json
from decimal import Decimal
from importlib.util import module_from_spec, spec_from_file_location

import pytest
from django.core.serializers.json import DjangoJSONEncoder
from django.db import models
from django.db.models.sql import InsertQuery, UpdateQuery

from django_bolt import _orm_json_encoder, _orm_resolved
from django_bolt._orm_eligibility import can_bind

from . import test_orm_django_json_encoder as encoded

postgres = encoded.postgres


class Document(models.Model):
    encoded = models.JSONField(encoder=json.JSONEncoder)
    decoded = models.JSONField(decoder=json.JSONDecoder)
    both = models.JSONField(encoder=json.JSONEncoder, decoder=json.JSONDecoder)
    typed = models.JSONField(encoder=DjangoJSONEncoder, decoder=json.JSONDecoder)

    class Meta:
        app_label = "standard_json_codecs"


def _typed(value, postgres):
    # Jsonb wrappers compare by identity. Compare their payload and deferred
    # encoder without running serialization ahead of psycopg.
    if type(value) is postgres.Database.types.json.Jsonb:
        return type(value), value.obj, value.dumps
    if type(value) in (list, tuple):
        return type(value), tuple(_typed(child, postgres) for child in value)
    return type(value), value


def _check(query, postgres, *, worker):
    compiler = query.clone().get_compiler(connection=postgres)
    if worker:
        assert _orm_resolved.compile_statement(compiler) is None
    statement = _orm_resolved.compile_statement(compiler, extensions=worker)
    expected = query.clone().get_compiler(connection=postgres).as_sql()
    assert _typed(statement, postgres) == _typed(expected, postgres)
    for _, params in statement if type(query) is InsertQuery else (statement,):
        assert can_bind(params, postgres.Database)
    assert postgres.connection is None
    return statement


@pytest.mark.parametrize("name", ["encoded", "decoded", "both", "typed"])
def test_active_json_paths_and_values_match_django(postgres, name):
    data = {"k": "text", "nested": [1, False, None]}
    field = Document._meta.get_field(name)
    for qs in (
        Document.objects.filter(**{name: data}),
        Document.objects.filter(**{name + "__k": "text"}).values("pk"),
        Document.objects.filter(**{name + "__k__iexact": "Text"}),
        Document.objects.filter(**{name + "__has_key": "nested"}),
        Document.objects.filter(**{name + "__contains": data}),
        Document.objects.annotate(v=models.Value(data, output_field=field)).values("v"),
    ):
        _check(qs.query, postgres, worker=field.decoder is not None)


def test_explicit_encoder_keeps_deferred_parameters_on_writes(postgres):
    field = Document._meta.get_field("encoded")
    data = {"k": "café"}
    update = Document.objects.filter(pk=1).query.chain(UpdateQuery)
    update.add_update_values({"encoded": data})
    _, params = _check(update, postgres, worker=False)
    assert params[0].dumps(params[0].obj) == json.dumps(data, cls=json.JSONEncoder)
    insert = InsertQuery(Document)
    insert.insert_values([field], [Document(encoded=data), Document(encoded={"k": "another"})])
    _check(insert, postgres, worker=True)


def test_invalid_encoding_is_deferred_until_parameter_binding(postgres):
    query = Document.objects.filter(encoded={"amount": Decimal("1.5")}).query
    _, params = _check(query, postgres, worker=False)
    with pytest.raises(TypeError, match="Decimal"):
        params[0].dumps(params[0].obj)


def _unexpected(*args, **kwargs):
    raise AssertionError("Codec hooks must not run during SQL eligibility or parameter checks.")


@pytest.mark.parametrize(
    ("owner", "name"),
    [
        (json, "JSONEncoder"),
        (json.encoder, "JSONEncoder"),
        (json.JSONEncoder, "__init__"),
        (json.JSONEncoder, "encode"),
        (json.JSONEncoder, "iterencode"),
        (json.JSONEncoder, "default"),
        (json.JSONEncoder, "indent"),
        (json.encoder, "c_make_encoder"),
        (json, "dumps"),
    ],
)
def test_recheck_encoder_before_sql_and_after_preparation(postgres, monkeypatch, owner, name):
    compiler = Document.objects.filter(encoded={"k": "text"}).query.get_compiler(connection=postgres)
    _, params = _orm_resolved.compile_statement(compiler)
    assert can_bind(params, postgres.Database)
    with monkeypatch.context() as patch:
        patch.setattr(owner, name, property(_unexpected) if name == "indent" else _unexpected, raising=False)
        assert _orm_resolved.compile_statement(compiler) is None
        assert not can_bind(params, postgres.Database)
        _orm_json_encoder._guard.cache_clear()
        assert _orm_resolved.compile_statement(compiler) is None
    assert can_bind(params, postgres.Database)


@pytest.mark.parametrize(
    ("owner", "name"),
    [
        (json, "JSONDecoder"),
        (json.decoder, "JSONDecoder"),
        (json.JSONDecoder, "__init__"),
        (json.JSONDecoder, "decode"),
        (json.JSONDecoder, "raw_decode"),
        (json.JSONDecoder, "parse_string"),
        (json.decoder, "scanstring"),
        (json.scanner, "make_scanner"),
        (json, "loads"),
    ],
)
def test_recheck_decoder_without_executing_hooks(postgres, monkeypatch, owner, name):
    compiler = Document.objects.filter(decoded__k="text").query.get_compiler(connection=postgres)
    assert _orm_resolved.compile_statement(compiler, extensions=True) is not None
    with monkeypatch.context() as patch:
        patch.setattr(owner, name, property(_unexpected) if name == "parse_string" else _unexpected, raising=False)
        assert _orm_resolved.compile_statement(compiler, extensions=True) is None
        _orm_json_encoder._decoder_guard.cache_clear()
        assert _orm_resolved.compile_statement(compiler, extensions=True) is None
    assert _orm_resolved.compile_statement(compiler, extensions=True) is not None


def test_subclasses_do_not_inherit_standard_codec_eligibility(postgres, monkeypatch):
    class Encoder(json.JSONEncoder):
        encode = _unexpected

    class Decoder(json.JSONDecoder):
        decode = _unexpected

    field = Document._meta.get_field("both")
    compiler = Document.objects.filter(both={"k": 1}).query.get_compiler(connection=postgres)
    for name, custom in (("encoder", Encoder), ("decoder", Decoder)):
        with monkeypatch.context() as patch:
            patch.setattr(field, name, custom)
            assert _orm_resolved.compile_statement(compiler) is None
            assert _orm_resolved.compile_statement(compiler, extensions=True) is None


@pytest.mark.parametrize(
    ("module", "name"),
    [
        (json, "dumps"),
        (json.encoder, "c_make_encoder"),
        (json.encoder, "encode_basestring_ascii"),
        (json.encoder, "_make_iterencode"),
        (json.decoder, "scanstring"),
        (json.scanner, "make_scanner"),
    ],
)
def test_replacements_installed_before_guard_import_are_rejected(postgres, monkeypatch, module, name):
    field = Document._meta.get_field("decoded")
    assert _orm_json_encoder.ordinary_encoder(json.JSONEncoder)
    assert _orm_json_encoder.ordinary_encoder(DjangoJSONEncoder)
    assert _orm_json_encoder.ordinary_decoder_field(field)
    spec = spec_from_file_location("django_bolt._fresh_json_codecs", _orm_json_encoder.__file__)
    fresh = module_from_spec(spec)
    monkeypatch.setattr(module, name, _unexpected)
    spec.loader.exec_module(fresh)
    if module is json:
        value = postgres.Database.types.json.Jsonb({"k": "text"}, dumps=json.dumps)
        assert not fresh.ordinary_parameter(value)
        assert not fresh.ordinary_decoder_field(field)
    elif module is json.encoder:
        assert not fresh.ordinary_encoder(json.JSONEncoder)
        assert not fresh.ordinary_encoder(DjangoJSONEncoder)
    else:
        assert not fresh.ordinary_decoder_field(field)


@pytest.mark.parametrize("target", ["instance", "method", "attributes", "class"])
def test_plain_jsonb_rechecks_the_default_encoder_before_binding(postgres, monkeypatch, target):
    params = (
        postgres.ops.adapt_json_value({"k": "text"}, None),
        postgres.Database.types.json.Jsonb({"k": "text"}),
    )
    compiler = Document.objects.filter(decoded={"k": "text"}).query.get_compiler(connection=postgres)
    assert _orm_resolved.compile_statement(compiler, extensions=True) is not None
    assert all(can_bind((param,), postgres.Database) for param in params)
    with monkeypatch.context() as patch:
        if target == "instance":
            patch.setattr(json, "_default_encoder", json.JSONEncoder())
        elif target == "method":
            patch.setitem(vars(json._default_encoder), "encode", _unexpected)
        elif target == "attributes":
            patch.setattr(json._default_encoder, "__dict__", dict(vars(json._default_encoder), default=_unexpected))
        else:
            patch.setattr(json.JSONEncoder, "encode", _unexpected)
        assert _orm_resolved.compile_statement(compiler, extensions=True) is None
        assert all(not can_bind((param,), postgres.Database) for param in params)
    assert all(can_bind((param,), postgres.Database) for param in params)
