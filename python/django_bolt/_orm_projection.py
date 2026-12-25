"""Check the current SELECT columns of an already-built values() or values_list() query."""

from __future__ import annotations

from django.db.models import query
from django.db.models.expressions import Col
from django.db.models.sql.query import Query

from . import _core, _orm_root
from ._orm_eligibility import _PREDICATE_FLAGS
from ._orm_hooks import constants, django_hooks
from ._orm_rows import (
    BaseIterable,
    FlatValuesListIterable,
    NamedValuesListIterable,
    ValuesIterable,
    ValuesListIterable,
    standard_iterator,
)

_ITERABLES = (ValuesIterable, ValuesListIterable, NamedValuesListIterable, FlatValuesListIterable)
_HOOKS = _core._OrmGuard(
    (
        constants(vars(query), **{cls.__name__: cls for cls in _ITERABLES}),
        *django_hooks((*_ITERABLES, BaseIterable), ("__new__", "__init__", "__getattribute__", "__setattr__")).values(),
    )
)
# Query.get_aggregation() and ResolvedOuterRef.resolve_expression() can
# leave their flags on a field's shared cached_col. Only accept the
# ordinary local column result of either operation.
_COLUMN = _PREDICATE_FLAGS | {
    "alias",
    "target",
    "output_field",
    "identity",
    "_constructor_args",
    "contains_subquery",
    "possibly_multivalued",
}


_LOADING = _core._OrmGuard(
    tuple(
        django_hooks(
            (Query,),
            (
                "add_immediate_loading",
                "add_deferred_loading",
                "get_select_mask",
                "_get_only_select_mask",
                "_get_defer_select_mask",
                "get_meta",
            ),
        ).values()
    )
)


def standard_loading():
    return _LOADING.unchanged()


def loaded_attributes(schema, names, defer):
    """Return the attributes that only() or defer() loads. Django handles relations and errors."""
    if not schema.names or not standard_loading():
        return None
    selected = set()
    for name in names:
        if type(name) is not str:
            return None
        # Only only() knows this alias.
        if name == "pk" and not defer:
            continue
        index = next((i for i, (_, _, column, _) in enumerate(schema._fields) if name in column[:2]), None)
        if index is None:
            return None
        selected.add(index)
    key = schema._checks.position(schema._pk)
    return tuple(
        column[1] for i, (_, _, column, _) in enumerate(schema._fields) if i == key or (i in selected) is not defer
    )


def ordered_column(col, table, field, output=None):
    # ORDER BY hashes all selected columns. Check cached identities without calling user code.
    values = col.__dict__
    args = values.get("_constructor_args")
    if type(args) is not tuple or len(args) != 2:
        return False
    positional, keywords = args
    if (
        type(positional) is not tuple
        or len(positional) != (2 if output is None else 3)
        or (output is not None and positional[2] is not output)
        or positional[0] is not table
        or positional[1] is not field
        or type(keywords) is not dict
        or keywords
    ):
        return False
    if "identity" not in values:
        return True
    key = values["identity"]
    if type(key) is not tuple or len(key) != 4 or key[0] is not Col:
        return False
    for part in key[1:]:
        if type(part) is not tuple or len(part) != 2 or type(part[0]) is not str:
            return False
    if key[1][1] is not table or (output is None) != (key[3][1] is None):
        return False
    for _, target in key[2:]:
        if target is not None and (
            type(target) is not tuple or len(target) != 2 or type(target[0]) is not str or type(target[1]) is not str
        ):
            return False
    return key[2][1] is not None


def _with_annotations(fields, data):
    """Separate the model columns. An annotate() after values() appends its own names."""
    selected, mask = data.get("selected"), data.get("annotation_select_mask")
    if not fields or type(selected) is not dict or type(mask) is not set:
        return None
    for name, index in selected.items():
        if type(name) is not str or (type(index) is str and (index != name or name not in data["annotations"])):
            return None
    columns = {name: index for name, index in selected.items() if type(index) is not str}
    names = tuple(selected)
    if (
        any(type(name) is not str for name in (*fields, *mask))
        or names[: len(fields)] != fields
        or any(name in columns for name in names[len(fields) :])
        or mask != selected.keys() - columns.keys()
    ):
        return None
    return names, columns


def matches(qs, data, schema, ordered, sources):
    """Return the selected names if the iterator, SQL aliases, and resolved expressions still agree."""
    names = fields = qs._fields
    selected = data.get("selected")
    if data["annotations"]:
        if (split := _with_annotations(fields, data)) is None:
            return None
        names, selected = split
        fields = tuple(selected)
    elif "annotation_select_mask" in data and (type(mask := data["annotation_select_mask"]) is not set or mask):
        return None
    return names if _columns_match(qs, data, schema, ordered, sources, fields, selected) else None


def _columns_match(qs, data, schema, ordered, sources, fields, selected):
    names = fields if data["annotations"] else fields or schema.names
    if (
        not _HOOKS.unchanged()
        or not _orm_root.standard_projection()
        or not standard_iterator(qs._iterable_class)
        or data.get("select_related") is not False
        or data.get("default_cols") is not False
        or type(deferred := data.get("deferred_loading")) is not tuple
        or len(deferred) != 2
        or type(deferred[0]) is not frozenset
        or deferred[0]
        or deferred[1] is not True
        or data.get("_extra_select_cache") is not None
        or type(columns := data.get("select")) is not tuple
        or type(values := data.get("values_select")) is not tuple
        or not len(columns) == len(values) == len(names)
    ):
        return False
    if "extra_select_mask" in data and (type(mask := data["extra_select_mask"]) is not set or mask):
        return False
    if fields or data["annotations"]:
        if type(selected) is not dict or len(aliases := tuple(selected.items())) != len(fields):
            return False
        for i, (name, index) in enumerate(aliases):
            if (
                type(index) is not int
                or index != i
                or type(name) is not str
                or type(fields[i]) is not str
                or name != fields[i]
            ):
                return False
    elif selected is not None:
        return False

    for name, value, col in zip(names, values, columns, strict=True):
        if type(value) is not str or value != name or type(col) is not Col or type(attrs := vars(col)) is not dict:
            return False
        for key in attrs:
            if type(key) is not str or key not in _COLUMN:
                return False
        if (
            attrs.get("contains_aggregate", False) is not False
            or attrs.get("contains_over_clause", False) is not False
            or attrs.get("contains_subquery", False) is not False
            # OuterRef() sets this flag on the shared column of a field. A SELECT does not read it.
            or type(attrs.get("possibly_multivalued", False)) is not bool
            or type(alias := attrs.get("alias")) is not str
            or (source := sources.get(alias)) is None
        ):
            return False
        prefix, table = source
        if alias is not table._table or (i := table._checks.position(attrs.get("target"))) is None:
            return False
        field, _, column, _ = table._fields[i]
        if name == "pk":
            if table is not schema or field is not table._pk:
                return False
        elif name != prefix + column[0] and name != prefix + column[1]:
            return False
        # ForeignKey.get_col() gives the target field to a fresh Col.
        relation = table._targets.get(i)
        output = relation[1] if relation is not None else None
        if output is None and vars(field).get("cached_col") is not col:
            return False
        if attrs.get("output_field") is not (field if output is None else output):
            return False
        if ordered and not ordered_column(col, table._table, field, output):
            return False
    return True
