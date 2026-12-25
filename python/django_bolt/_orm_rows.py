"""Build Django objects and projections from decoded rows."""

from __future__ import annotations

from collections import namedtuple
from functools import _lru_cache_wrapper
from typing import Any, Protocol

from django.db import connections, models
from django.db.models import DEFERRED, Model, QuerySet, query, utils
from django.db.models import base as model_base
from django.db.models.base import ModelBase, ModelState
from django.db.models.fields.files import FileDescriptor, ImageFileDescriptor
from django.db.models.fields.related_descriptors import ForeignKeyDeferredAttribute
from django.db.models.fields.reverse_related import ManyToOneRel, OneToOneRel
from django.db.models.options import Options
from django.db.models.query import (
    BaseIterable,
    FlatValuesListIterable,
    ModelIterable,
    NamedValuesListIterable,
    RelatedPopulator,
    ValuesIterable,
    ValuesListIterable,
    get_related_populators,
)
from django.db.models.query_utils import DeferredAttribute
from django.db.models.signals import post_init, pre_init
from django.db.models.sql.compiler import SQLCompiler

from . import _core
from ._orm_hooks import constants, django_hooks, original, stock
from ._orm_schema import _KINDS


def _uses(cls, name, original):
    """Check an inherited method without binding a descriptor."""
    if type(cls) is not type and type(cls) is not ModelBase:
        return False
    for base in cls.__mro__:
        if name in (attrs := vars(base)):
            return attrs[name] is original
    return False


_iterator_checks = {
    cls: _core._OrmGuard((constants(cls, __iter__=original(cls, "__iter__")),)).unchanged
    for cls in (ModelIterable, ValuesIterable, ValuesListIterable, FlatValuesListIterable, NamedValuesListIterable)
}
_row_factory = vars(query).get("create_namedtuple_class")
_fetch_one = getattr(models, "FETCH_ONE", None)
_fetch_raise = getattr(models, "FETCH_RAISE", None)
_db_property = original(QuerySet, "db", property)
_standard_db = _core._OrmGuard((constants(QuerySet, db=_db_property),)).unchanged
_get_related_selections = original(SQLCompiler, "get_related_selections")
_from_db = original(Model, "from_db", classmethod)
_model_hooks = frozenset({"__init__", "__new__", "__setattr__", "__getattribute__", "__dict__", "_state", "from_db"})


def _state_checks():
    """Assign state directly only while Django's descriptors have no setters."""
    attrs = vars(ModelState)
    members = {"adding": True, "db": None}
    descriptors = [("fields_cache", model_base.ModelStateFieldsCacheDescriptor)]
    if _fetch_one is not None:
        descriptors.append(("fetch_mode", model_base.ModelStateFetchModeDescriptor))
    for name, cls in descriptors:
        descriptor = attrs.get(name)
        members[name] = descriptor if type(descriptor) is cls else object()
        yield constants(cls, ("__set__", "__delete__"), __get__=original(cls, "__get__"))
    yield constants(attrs, ("__init__", "__new__", "__setattr__", "__getattribute__"), **members)


_model_guard = _core._OrmGuard(
    (
        constants(
            vars(Model),
            ("__new__", "__setattr__", "__getattribute__", "_state"),
            __init__=original(Model, "__init__"),
            from_db=_from_db,
        ),
        constants(vars(model_base), ModelState=ModelState),
        *_state_checks(),
        constants(DeferredAttribute, ("__set__", "__delete__", "__getattribute__", "field")),
    )
)
_file_guard = _core._OrmGuard(
    (
        *django_hooks((models.FileField, models.ImageField), ("__getattribute__",)).values(),
        *django_hooks((FileDescriptor, ImageFileDescriptor), ("__set__", "__getattribute__", "field")).values(),
    )
)
_json_guard = _core._OrmGuard(
    tuple(django_hooks((models.JSONField,), ("from_db_value", "__getattribute__", "decoder")).values())
)
_fk_guard = _core._OrmGuard(
    (
        *django_hooks((models.ForeignKey, models.OneToOneField), ("is_cached", "__getattribute__")).values(),
        constants(
            ForeignKeyDeferredAttribute,
            ("__getattribute__", "field"),
            __set__=original(ForeignKeyDeferredAttribute, "__set__"),
        ),
    )
)

# On a fresh instance a foreign key has no cached relation to invalidate.
# File descriptors store the path and construct the FieldFile on first access.
# Check each field class before the row guard reads the field's dictionary.
_row_guard = _core._OrmRowGuard(
    (
        (models.ForeignKey, ForeignKeyDeferredAttribute, _fk_guard, True),
        (models.OneToOneField, ForeignKeyDeferredAttribute, _fk_guard, True),
        (models.FileField, FileDescriptor, _file_guard, False),
        (models.ImageField, ImageFileDescriptor, _file_guard, False),
        *(
            (
                cls,
                DeferredAttribute,
                _core._OrmGuard(tuple(django_hooks((cls,), ("__getattribute__",)).values())),
                False,
            )
            for cls in _KINDS
            if cls is not models.FileField and cls is not models.ImageField
        ),
    ),
    tuple(_model_hooks),
    _model_guard,
    DeferredAttribute,
)


def _named_checks():
    """NamedValuesListIterable calls Django's cached factory and its parent's iterator."""
    if type(_row_factory) is not _lru_cache_wrapper:
        return None
    wrapped = vars(_row_factory).get("__wrapped__")
    if (
        not stock("create_namedtuple_class", wrapped)
        or wrapped.__globals__ is not vars(utils)
        or wrapped.__qualname__ != "create_namedtuple_class"
    ):
        return None
    return _core._OrmGuard(
        (
            constants(
                vars(query), NamedValuesListIterable=NamedValuesListIterable, create_namedtuple_class=_row_factory
            ),
            constants(vars(utils), create_namedtuple_class=_row_factory, namedtuple=namedtuple),
            constants(vars(_row_factory), __wrapped__=wrapped),
            constants(NamedValuesListIterable, ("__init__", "__new__")),
            constants(
                vars(ValuesListIterable), ("__init__", "__new__"), __iter__=original(ValuesListIterable, "__iter__")
            ),
            constants(BaseIterable, ("__new__",), __init__=original(BaseIterable, "__init__")),
        )
    )


_named_guard = _named_checks()


def standard_iterator(iterable: type) -> bool:
    """Select only the original Django iterators that Bolt implements."""
    return type(iterable) is type and (check := _iterator_checks.get(iterable)) is not None and check()


def _has_listeners(model: type[Model]) -> bool:
    # Signal.send() also skips the receiver lookup when no one has connected.
    return bool(
        (pre_init.receivers and pre_init.has_listeners(model))
        or (post_init.receivers and post_init.has_listeners(model))
    )


def _abstract_bases(model: type[Model]) -> bool:
    """Django copies fields from abstract bases but still inherits their hooks."""
    mro = model.__mro__
    # Exclude mixins after Model as well as those before it.
    tail = len(Model.__mro__)
    if mro[-tail:] != Model.__mro__:
        return False
    for base in mro[1:-tail]:
        if type(base) is not ModelBase:
            return False
        attrs = vars(base)
        options = attrs.get("_meta")
        if (
            type(options) is not Options
            or object.__getattribute__(options, "__dict__").get("abstract") is not True
            or not attrs.keys().isdisjoint(_model_hooks)
        ):
            return False
    return True


def _scalar_model(model: type[Model], names: tuple[str, ...] | list[str]) -> bool | None:
    """Check each batch. Return None for Django, False for models with file or relation setters."""
    if type(model) is not ModelBase or (model.__bases__ != (Model,) and not _abstract_bases(model)):
        return None
    attrs = vars(model)
    options = attrs.get("_meta")
    if type(options) is not Options or options.abstract or _has_listeners(model):
        return None
    fields = options.concrete_fields
    if not isinstance(fields, tuple):
        return None
    if len(names) < len(fields):
        # only() and defer() load a subset, in the order of the model.
        fields = tuple(field for field in fields if field.attname in names)
    return _row_guard.assignment(attrs, fields, tuple(names))


def _plain(model: type[Model], names: tuple[str, ...] | list[str]) -> bool:
    return _scalar_model(model, names) is not None


def native_supported(queryset: QuerySet, names: tuple[str, ...]) -> bool:
    """Check the result shape before SQL. The native compiler checks field converters."""
    iterable = queryset._iterable_class
    if not names or not standard_iterator(iterable):
        return False
    if not (_standard_db() if type(queryset) is QuerySet else _uses(type(queryset), "db", _db_property)):
        return False
    if iterable is NamedValuesListIterable:
        return (
            _named_guard is not None
            and _named_guard.unchanged()
            and type(names) is tuple
            and all(type(name) is str for name in names)
        )
    if iterable is not ModelIterable:
        return True
    model = queryset.model
    mode = getattr(queryset, "_fetch_mode", None)
    return (
        not queryset._known_related_objects
        and (mode is None or mode is _fetch_one or mode is _fetch_raise)
        and _plain(model, names)
    )


class ProjectedRows:
    """Drop hidden ORDER BY columns before constructing any result objects."""

    __slots__ = ("shape", "width")

    def __init__(self, shape, names, children=()):
        self.shape = shape
        self.width = len(names) + sum(len(labels) for _, _, labels in children)

    def project(self, rows):
        if rows and len(rows[0]) > self.width:
            return [row[: self.width] for row in rows]
        return rows


class ConvertedRows:
    """Apply Django's JSON semantics before any model, tuple or dictionary sees the row."""

    __slots__ = ("columns", "shape")

    def __init__(self, shape, columns):
        self.shape = shape
        self.columns = columns

    def build(self, queryset, rows, alias, *, defer_hooks):
        decoded = self.decode(rows, connections[alias], defer_hooks)
        if decoded is None:
            return None
        return native_rows(queryset, self.shape, decoded, alias, defer_hooks=defer_hooks)

    def decode(self, rows, wrapper, defer_hooks):
        if defer_hooks and (
            not _json_guard.unchanged()
            or any(
                type(field) is not models.JSONField
                or type(data := vars(field)) is not dict
                or "from_db_value" in data
                or data.get("decoder") is not None
                for _, field, _ in self.columns
            )
        ):
            return None
        converters = [(index, field.from_db_value, col) for index, field, col in self.columns]
        return _core._orm_convert_rows(rows, converters, wrapper)


def native_shape(queryset: QuerySet, names: tuple[str, ...]):
    """Django validates names before SQL and uses the same row class for every chunk."""
    return _row_factory(*names) if queryset._iterable_class is NamedValuesListIterable else names


def with_converters(shape, names, conversions):
    """Map SQL result positions to converters after resolving every projection."""
    if conversions:
        columns = tuple(
            (i, field, field.cached_col) for i, name in enumerate(names) if (field := conversions.get(name)) is not None
        )
        if columns:
            return ConvertedRows(shape, columns)
    return shape


class RowShape(Protocol):
    """Metadata for SELECTs with additional columns or conversions."""

    def build(self, queryset: QuerySet, rows: list, alias: str, *, defer_hooks: bool) -> list | None: ...


def row_constructor(model, mode):
    """Django 6.1 still accepts from_db() overrides without a fetch_mode parameter."""
    return model.from_db if mode is None else query._get_from_db(model, mode)


# RelatedPopulator visits each selected model and sets both caches for a
# one-to-one relation. Preserve those hooks if an application changes them.
_related_guard = _core._OrmGuard(
    (
        *django_hooks(
            (models.ForeignKey, models.OneToOneField, ManyToOneRel, OneToOneRel),
            ("__getattribute__", "set_cached_value", "get_accessor_name", "cache_name", "accessor_name", "unique"),
        ).values(),
        constants(
            vars(query),
            RelatedPopulator=RelatedPopulator,
            get_related_populators=get_related_populators
            if stock("get_related_populators", get_related_populators)
            else None,
        ),
        constants(
            RelatedPopulator,
            __init__=original(RelatedPopulator, "__init__"),
            populate=original(RelatedPopulator, "populate"),
        ),
    )
)


class _RelatedShape:
    """Keep the selected columns and both ends of each relationship for one statement."""

    __slots__ = ("fields", "links", "root")

    def __init__(self, root, links, fields):
        self.root = root
        self.links = links
        self.fields = fields

    def build(self, queryset, rows, alias, *, defer_hooks):
        if not rows:
            return []
        mode = getattr(queryset, "_fetch_mode", None)
        if not self.unchanged():
            return None if defer_hooks else self.django_rows(rows, alias, mode)
        return _core._orm_related_rows(self.root, self.links, rows, alias, ModelState, mode, DEFERRED)

    def unchanged(self):
        if not _related_guard.unchanged() or not _plain(*self.root):
            return False
        for (_, model, names, _, local, remote), (field, back) in zip(self.links, self.fields, strict=True):
            if (
                not _plain(model, names)
                or not _same_cache(field, local)
                or (back is not None and not _same_cache(back, remote))
            ):
                return False
        return True

    def django_rows(self, rows, alias, mode):
        """Reuse Django's population order on the fetched columns if a hook appeared during I/O."""
        root, names = self.root
        infos = [{}]
        select = [(field.cached_col,) for field in root._meta.concrete_fields]
        for (parent, model, labels, *_), (field, back) in zip(self.links, self.fields, strict=True):
            info = {
                "model": model,
                "select_fields": range(len(select), len(select) + len(labels)),
                "from_parent": False,
                "local_setter": field.set_cached_value,
                "remote_setter": back.set_cached_value if back is not None else lambda _obj, _parent: None,
            }
            infos[parent].setdefault("related_klass_infos", []).append(info)
            infos.append(info)
            select.extend((column.cached_col,) for column in model._meta.concrete_fields)
        from_db = row_constructor(root, mode)
        if mode is None:
            populators = query.get_related_populators(infos[0], select, alias)
        else:
            populators = query.get_related_populators(infos[0], select, alias, mode)
        fields = list(names)
        objects = []
        for row in rows:
            obj = from_db(alias, fields, row[: len(names)])
            for populator in populators:
                populator.populate(row, obj)
            objects.append(obj)
        return objects


def _same_cache(field, name):
    return "set_cached_value" not in vars(field) and field.cache_name is name


def related_shape(queryset, names, children):
    """Resolve a depth-first list of (parent index, relation, child attnames)."""
    if queryset._iterable_class is not ModelIterable or not native_supported(queryset, names):
        return None
    return related_children(queryset.model, names, children)


def related_children(root, names, children):
    """Validate the related models after native_supported() checks the root."""
    if not _related_guard.unchanged():
        return None
    links = []
    fields = []
    for parent, relation, labels in children:
        if not 0 <= parent <= len(links):
            return None
        source = root if not parent else links[parent - 1][1]
        if type(relation) is models.ForeignKey or type(relation) is models.OneToOneField:
            reverse = relation.remote_field
            if type(reverse) is not ManyToOneRel and type(reverse) is not OneToOneRel:
                return None
            target = reverse.model
            back = reverse if relation.unique else None
        elif type(relation) is ManyToOneRel or type(relation) is OneToOneRel:
            back = relation.field
            if (type(back) is not models.ForeignKey and type(back) is not models.OneToOneField) or not back.unique:
                return None
            target = back.model
        else:
            return None
        if relation.model is not source or not _plain(target, labels):
            return None
        if "set_cached_value" in vars(relation) or (back is not None and "set_cached_value" in vars(back)):
            return None
        local = relation.cache_name
        remote = back.cache_name if back is not None else None
        if type(local) is not str or (back is not None and type(remote) is not str):
            return None
        pk = target._meta.pk.attname
        if pk not in labels:
            return None
        links.append((parent, target, labels, labels.index(pk), local, remote))
        fields.append((relation, back))
    return _RelatedShape((root, names), tuple(links), tuple(fields))


def native_rows(
    queryset: QuerySet,
    shape: tuple[str, ...] | type[tuple] | RowShape | ProjectedRows,
    rows: list,
    alias: str,
    *,
    defer_hooks: bool = False,
) -> list | None:
    """Build decoded rows. With defer_hooks, return None before running new hooks that can query on a thread."""
    if type(shape) is ProjectedRows:
        rows = shape.project(rows)
        shape = shape.shape
    if type(shape) is type:
        new = tuple.__new__
        return [new(shape, row) for row in rows]
    if type(shape) is not tuple:
        return shape.build(queryset, rows, alias, defer_hooks=defer_hooks)
    names = shape
    iterable = queryset._iterable_class
    if not rows or iterable is ValuesListIterable:
        # The driver already returns a list of tuples.
        return rows
    if iterable is FlatValuesListIterable:
        return [row[0] for row in rows]
    if iterable is ValuesIterable:
        return _core._orm_dict_rows(names, rows)
    model = queryset.model
    mode = getattr(queryset, "_fetch_mode", None)
    # A receiver or model hook can change while PostgreSQL processes the query.
    scalar = _scalar_model(model, names)
    if scalar is None:
        if defer_hooks:
            return None
        from_db = row_constructor(model, mode)
        fields = list(names)
        return [from_db(alias, fields, row) for row in rows]
    return _core._orm_model_rows(model, names, rows, alias, ModelState, mode, DEFERRED, scalar)


def _django_rows(from_db: Any, alias: str, names: tuple[str, ...] | list[str], rows: Any, mode: Any) -> list:
    if mode is None:  # Django 5.2 and 6.0
        return [from_db(alias, names, row) for row in rows]
    return [from_db(alias, names, row, fetch_mode=mode) for row in rows]


def _compiled_related(queryset, compiler, rows, alias, mode):
    """A Django compiler can supply the same contiguous columns as a native plan."""
    if (
        len(rows) < 4
        or compiler.klass_info["model"] is not queryset.model
        or compiler.query._filtered_relations
        or compiler.query.extra_select
        or compiler.query.deferred_loading[0]
        or not _uses(type(compiler), "get_related_selections", _get_related_selections)
    ):
        return None
    # Parent links in multi-table inheritance can reuse noncontiguous columns.
    # Keep them with Django. Check the actual order from get_select().
    children = []
    start = 0
    pending = [(0, compiler.klass_info)]
    while pending:
        parent, info = pending.pop()
        positions = info["select_fields"]
        if info.get("from_parent") or not positions or any(pos != start + n for n, pos in enumerate(positions)):
            return None
        labels = tuple(compiler.select[pos][0].target.attname for pos in positions)
        if start:
            field = info["field"]
            if type(field) is not models.ForeignKey and type(field) is not models.OneToOneField:
                return None
            children.append((parent, field.remote_field if info["reverse"] else field, labels))
        else:
            names = labels
        start += len(positions)
        pending.extend((len(children), child) for child in reversed(info.get("related_klass_infos", ())))
    if start != compiler.col_count or (shape := related_shape(queryset, names, children)) is None:
        return None
    converted = compiler.results_iter((rows,), tuple_expected=True)
    return _core._orm_related_rows(shape.root, shape.links, converted, alias, ModelState, mode, DEFERRED)


def model_rows(queryset: QuerySet, compiler: Any, rows: list, alias: str) -> list | None:
    """Return None when ModelIterable must populate relationships, peers, or custom hooks."""
    info = compiler.klass_info
    if (
        not info
        or compiler.annotation_col_map
        or queryset._known_related_objects
        or not standard_iterator(ModelIterable)
        or not _uses(type(queryset), "db", _db_property)
    ):
        return None
    model = info["model"]
    mode = getattr(queryset, "_fetch_mode", None)
    if info.get("related_klass_infos"):
        return _compiled_related(queryset, compiler, rows, alias, mode)
    positions = info["select_fields"]
    if (
        not _uses(model, "from_db", _from_db)
        or (mode is not None and mode.track_peers)
        or not positions
        or positions[0] != 0
        or positions[-1] + 1 != compiler.col_count
    ):
        return None

    names = [compiler.select[i][0].target.attname for i in positions]
    # The checks cost more than the constructor savings for small results.
    if len(rows) >= 4 and (scalar := _scalar_model(model, names)) is not None:
        converted = compiler.results_iter((rows,), tuple_expected=True)
        return _core._orm_model_rows(model, tuple(names), converted, alias, ModelState, mode, DEFERRED, scalar)
    return _django_rows(model.from_db, alias, names, compiler.results_iter((rows,)), mode)
