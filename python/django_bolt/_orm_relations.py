"""Describe Django relationship paths for the native PostgreSQL compiler.

Only table metadata is shared. Predicates, bind values, join promotion and
the choice of which joins to omit belong to the Rust plan for each query.
"""

from __future__ import annotations

from functools import lru_cache, partial
from types import FunctionType, MethodType
from uuid import UUID

from django.conf import settings
from django.db import models
from django.db.backends.postgresql.compiler import SQLCompiler
from django.db.models.base import ModelBase
from django.db.models.fields import related_lookups
from django.db.models.fields.reverse_related import ManyToManyRel, ManyToOneRel, OneToOneRel
from django.db.models.query_utils import DeferredAttribute
from django.db.models.sql.datastructures import Join
from django.db.models.sql.query import Query
from django.utils import tree

from . import _core, _orm_schema
from ._orm_hooks import constants, django_hooks, original, stock

_FORWARD = (models.ForeignKey, models.OneToOneField)
_REVERSE = (ManyToOneRel, OneToOneRel)
_MANY = (models.ManyToManyField, ManyToManyRel)
_RELATIONS = _FORWARD + _REVERSE + _MANY
_REVERSE_LOOKUPS = ("get_lookup", "get_lookups", "get_transform")
_METHODS = (
    "__getattribute__",
    "get_joining_fields",
    "get_reverse_joining_fields",
    "get_path_info",
    "get_reverse_path_info",
    "get_extra_restriction",
    "related_query_name",
)
_CHECKS = _core._OrmGuard(
    (
        *django_hooks(_RELATIONS, (*_METHODS, "path_infos", "reverse_path_infos", "unique")).values(),
        *django_hooks(_REVERSE + (ManyToManyRel,), ("name", *_REVERSE_LOOKUPS)).values(),
        *django_hooks((models.ManyToManyField,), ("_get_path_info", "_get_m2m_attr", "_get_m2m_reverse_attr")).values(),
        *django_hooks((Join,), ("__init__", "as_sql", "as_postgresql")).values(),
        *django_hooks((Query,), ("setup_joins", "trim_joins", "join", "names_to_path", "add_select_related")).values(),
        *django_hooks((SQLCompiler,), ("get_related_selections", "find_ordering_name")).values(),
        constants(vars(Query), max_depth=5),
    )
)


class RelatedSchema:
    """Translate Rust's stable column numbers back to live Django fields."""

    __slots__ = (
        "_checks",
        "_columns",
        "_schemas",
        "_targets",
        "base",
        "children",
        "conversions",
        "names",
        "ordering",
        "paths",
        "plan",
        "related_names",
        "selection",
        "tables",
    )

    def __init__(self, graph, plan, selection, ordering):
        self.names = graph.tables[0].names
        self.base = graph.tables[0]
        self.tables = tuple(graph.tables)
        # Several SQL aliases may share one schema and the same live hooks.
        self._schemas = tuple(dict.fromkeys(self.tables))
        self.children = tuple(graph.children)
        self.paths = tuple(graph.paths)
        self.selection = selection
        self.ordering = ordering
        self.plan = plan
        self._columns = tuple(
            (index, local) for index, table in enumerate(self.tables) for local in range(len(table._fields))
        )
        self._checks = _core._OrmGuard(tuple(graph.checks))
        self._targets = graph.targets
        self.conversions = self.base.conversions
        self.related_names = self.names
        if any(table.conversions for table in self.tables):
            # A repeated model can occupy several aliases in the same SELECT.
            # Keep relation paths until the compiler fixes the final column order.
            prefixes = {index: path + "__" for path, index in graph.paths.items()}
            self.conversions = dict(self.conversions or {})
            for index, prefix in prefixes.items():
                if fields := self.tables[index].conversions:
                    self.conversions.update((prefix + name, field) for name, field in fields.items())
            self.related_names += tuple(
                prefixes[index] + name for index in graph.selected for name in self.tables[index].names
            )

    def _lookups(self, lookups):
        grouped = {}
        for index, key in lookups:
            table, field = self._columns[index]
            grouped.setdefault(self.tables[table], []).append((field, key))
        return grouped

    def can_filter(self, lookups):
        return (
            _CHECKS.unchanged()
            and self._checks.unchanged()
            and all(table.can_filter(keys) for table, keys in self._lookups(lookups).items())
        )

    def accepts(self, lookups):
        if not _CHECKS.unchanged() or not self._checks.unchanged():
            return False
        grouped = self._lookups(lookups)
        for table in self._schemas:
            if not table.accepts(grouped.get(table, ())):
                return False
            for target in table._indirect:
                if not _orm_schema._same_target(*target):
                    return False
        return True

    def changed_lookups(self, lookups):
        changed = {}
        for table, keys in self._lookups(lookups).items():
            changed.update(table.changed_lookups(keys))
        # A reverse relation delegates lookup registration to the source FK.
        for field, classes in tuple(changed.items()):
            if type(field) in _FORWARD:
                changed[field.remote_field] = classes
        return changed


def _column(table, field):
    return next((i for i, entry in enumerate(table._fields) if entry[0] is field), None)


def _table(model):
    if type(model) is not ModelBase:
        return None
    # Related models don't contribute their default ordering to the graph.
    return _orm_schema.schema_for(model) or _orm_schema._schema(model, bool(settings.USE_TZ), True)


def _through_fields(field, through, checks):
    """Use Django's own link selection, including self joins and through_fields."""
    remote = field.remote_field
    names = remote.through_fields
    if names is not None and (
        type(names) not in (tuple, list) or len(names) != 2 or any(type(name) is not str for name in names)
    ):
        return None
    if not through.accepts(()):
        return None
    forward = vars(field).get("m2m_field_name")
    reverse = vars(field).get("m2m_reverse_field_name")
    for accessor, method in (
        (forward, models.ManyToManyField._get_m2m_attr),
        (reverse, models.ManyToManyField._get_m2m_reverse_attr),
    ):
        if (
            type(accessor) is not partial
            or type(accessor.func) is not MethodType
            or accessor.func.__self__ is not field
            or accessor.func.__func__ is not method
            or len(accessor.args) != 2
            or accessor.args[0] is not remote
            or type(accessor.args[1]) is not str
            or accessor.args[1] != "name"
            or accessor.keywords
        ):
            return None
    try:
        first, second = forward(), reverse()
    except AttributeError:
        return None
    if type(first) is not str or type(second) is not str or first == second:
        return None
    checks.extend(
        (
            constants(
                vars(field),
                (*_METHODS, "_get_path_info"),
                remote_field=remote,
                m2m_field_name=forward,
                m2m_reverse_field_name=reverse,
                _m2m_name_cache=first,
                _m2m_reverse_name_cache=second,
            ),
            constants(vars(remote), through=remote.through, through_fields=names),
        )
    )
    keys = {link.name: link for link, _, _ in through._targets.values()}
    return (keys[first], keys[second]) if first in keys and second in keys else None


class _Graph:
    def __init__(self, base):
        self.tables = [base]
        self.paths = {}
        self.targets = {}
        self.links = []
        self.reverse_links = set()
        self.children = []
        self.selected = []
        self.checks = []

    def add(self, path, parent, field, reverse, child):
        if child is None or len(self.links) >= 64:
            return None
        source, target = (child, self.tables[parent]) if reverse else (self.tables[parent], child)
        left = _column(source, field)
        if left not in source._targets:
            return None
        right = _column(target, source._targets[left][1])
        if right is None:
            return None
        if path:
            self.targets[path] = child._pk if reverse else child._fields[right][0]
        if reverse:
            # A many-to-many path and an explicit path can use the same through field.
            # Let Django decide whether the two paths share an alias in this filter scope.
            edge = (parent, id(field))
            if edge in self.reverse_links:
                return None
            self.reverse_links.add(edge)
            left, right = right, left
        self.checks.append(constants(vars(field), _METHODS, remote_field=field.remote_field))
        self.links.append(
            (path, parent, left, right, reverse, reverse and not field.unique, child.plan, child._ordering)
        )
        self.tables.append(child)
        return len(self.links)

    def join(self, parent, path, relation):
        if path in self.paths:
            return self.paths[path]
        reverse = type(relation) in _REVERSE or type(relation) is ManyToManyRel
        field = relation.field if reverse else relation
        if type(field) not in (*_FORWARD, models.ManyToManyField):
            return None
        remote = field.remote_field
        if type(remote) not in (*_REVERSE, ManyToManyRel) or remote.field is not field:
            return None
        target = _table(field.model if reverse else remote.model)
        if target is None:
            return None
        # Reverse relations store related_query_name as data.
        self.checks.append(constants(vars(remote), _METHODS[:-1] + _REVERSE_LOOKUPS, field=field, model=remote.model))
        if type(field) is models.ManyToManyField:
            if type(remote) is not ManyToManyRel:
                return None
            through = _table(remote.through)
            if through is None or (pair := _through_fields(field, through, self.checks)) is None:
                return None
            first, second = pair
            if reverse:
                first, second = second, first
            parent = self.add("", parent, first, True, through)
            if parent is None:
                return None
            field = second
            reverse = False
        index = self.add(path, parent, field, reverse, target)
        if index is not None:
            self.paths[path] = index
        return index

    def resolve(self, path):
        parent = 0
        prefix = ""
        for name in path.split("__"):
            prefix = f"{prefix}__{name}" if prefix else name
            if prefix in self.paths:
                parent = self.paths[prefix]
                continue
            opts = self.tables[parent]._model._meta
            relation = opts._forward_fields_map.get(name) or opts.fields_map.get(name)
            if type(relation) not in _RELATIONS:
                # A trailing field name can precede a lookup, e.g.
                # author__name__startswith. Rust validates the full key.
                return True
            if relation.name != name:
                # writer_id is already a scalar. Other keys in this filter
                # can still require joins.
                return type(relation) in _FORWARD and relation.attname == name
            if (parent := self.join(parent, prefix, relation)) is None:
                return False
        return True

    def select(self, parent, source, prefix, wanted, depth=0):
        """Follow SQLCompiler.get_related_selections() in model field order."""
        if wanted is None and depth >= Query.max_depth:
            return True
        opts = self.tables[parent]._model._meta
        fields = [field for field in opts.local_fields if type(field) in _FORWARD]
        if wanted is not None:
            fields.extend(
                rel
                for rel in opts.related_objects
                if type(rel) in _REVERSE and type(rel.field) in _FORWARD and rel.field.unique
            )
        found = 0
        for relation in fields:
            name = relation.name
            if relation.model is not opts.model or type(name) is not str:
                return False
            if wanted is None:
                if relation.null:
                    continue
            elif name not in wanted:
                continue
            path = f"{prefix}__{name}" if prefix else name
            index = self.join(parent, path, relation)
            if index is None or not (names := self.tables[index].names):
                return False
            self.selected.append(index)
            self.children.append((source, relation, names))
            found += 1
            child = wanted[name] if wanted is not None else None
            if (child is None or child) and not self.select(index, len(self.children), path, child, depth + 1):
                return False
        return wanted is None or found == len(wanted)


@lru_cache(maxsize=128)
def _build(base, paths, selection, ordering, order_terms=()):
    if not _CHECKS.unchanged():
        return None
    graph = _Graph(base)
    for path in paths:
        if not graph.resolve(path):
            return None
    for term in order_terms:
        if (index := graph.paths.get(term)) is not None:
            for key in graph.tables[index]._ordering:
                if "__" in key and not graph.resolve(f"{term}__{key.removeprefix('-')}"):
                    return None
    if selection is None:
        if not graph.select(0, 0, "", None):
            return None
    elif selection:
        tree = {}
        for path in selection:
            branch = tree
            for part in path.split("__"):
                branch = branch.setdefault(part, {})
        if not graph.select(0, 0, "", tree):
            return None
    elif not graph.links and ordering is None:
        return base
    try:
        plan = base.plan.join_graph(graph.links, graph.selected, ordering)
    except UnicodeEncodeError:
        return None
    return RelatedSchema(graph, plan, selection, ordering) if plan is not None else None


def select_related(schema, fields):
    base, paths, previous, ordering = _parts(schema)
    if not fields:
        selection = None
    elif len(fields) == 1 and fields[0] is None:
        selection = ()
    elif all(type(key) is str and key.count("__") < 64 for key in fields):
        selection = tuple(dict.fromkeys((previous or ()) + fields))
    else:
        return None
    return _build(base, paths, selection, ordering)


def _parts(schema):
    if type(schema) is RelatedSchema:
        return schema.base, schema.paths, schema.selection, schema.ordering
    return schema, (), (), None


def _keys(keys):
    return tuple(dict.fromkeys(key.removeprefix("-") for key in keys if type(key) is str and key.count("__") <= 64))


def for_fields(schema, keys, *, order=False):
    base, paths, selection, ordering = _parts(schema)
    added = _keys(keys)
    if not added or (not order and all(path in paths for path in added)):
        return None
    return _build(base, paths + added, selection, ordering, added if order else ())


def filter_keys(args, kwargs):
    """Inspect only exact Q trees already accepted by the native parser."""
    seen = set()

    def visit(nodes, depth):
        if depth < 32:
            for node in nodes:
                if type(node) is tuple and len(node) == 2:
                    yield node[0]
                elif (
                    type(node) is models.Q
                    and id(node) not in seen
                    and type(children := vars(node).get("children")) is list
                ):
                    seen.add(id(node))
                    yield from visit(children, depth + 1)

    yield from visit(args, 0)
    yield from sorted(key for key in kwargs if type(key) is str)


def ordered_schema_for(model):
    if type(model) is not ModelBase:
        return None
    base = _orm_schema._schema(model, bool(settings.USE_TZ), True)
    if base is None:
        return None
    paths = _keys(base._ordering)
    return _build(base, paths, (), base._ordering, paths) if paths else None


def clear():
    _build.cache_clear()


# Django extracts a related instance's target value during filter(), before
# the object or a caller-owned __in list can change. Only read ordinary
# loaded attributes, never a deferred field or user-defined descriptor.
_INSTANCE_HOOKS = ("__getattribute__", "__getattr__", "_get_pk_val", "_is_pk_set", "resolve_expression", "as_sql")
_INSTANCE_OVERRIDES = frozenset((*_INSTANCE_HOOKS, "__dict__"))
_INSTANCE_CHECKS = _core._OrmGuard(
    (
        *django_hooks((models.Model,), _INSTANCE_HOOKS).values(),
        constants(vars(models.Q), ("__new__", "__getattribute__"), __init__=original(models.Q, "__init__")),
        constants(
            vars(tree.Node),
            ("__new__", "__getattribute__"),
            __init__=tree.Node.__init__
            if type(vars(tree.Node).get("__init__")) is FunctionType and tree.Node.__init__.__globals__ is vars(tree)
            else None,
        ),
        *django_hooks((Query,), ("resolve_lookup_value", "check_related_objects", "check_query_object_type")).values(),
        constants(vars(DeferredAttribute), ("__set__", "__delete__")),
        constants(
            vars(related_lookups),
            get_normalized_value=related_lookups.get_normalized_value
            if stock("get_normalized_value", related_lookups.get_normalized_value)
            else None,
        ),
    )
)


def _loaded_keys(values, target):
    model = type(values[0])
    if (
        type(model) is not ModelBase
        or model.__bases__ != (models.Model,)
        or not _INSTANCE_OVERRIDES.isdisjoint(vars(model))
        or (opts := _orm_schema._options(model)) is None
    ):
        return None
    names = []
    for field in (opts["pk"], target):
        name = object.__getattribute__(field, "__dict__").get("attname")
        if (
            type(name) is not str
            or type(descriptor := vars(model).get(name)) is not DeferredAttribute
            or vars(descriptor).get("field") is not field
        ):
            return None
        names.append(name)
    keys = []
    for value in values:
        if type(value) is not model:
            return None
        data = object.__getattribute__(value, "__dict__")
        if type(data) is not dict or "_meta" in data or not _INSTANCE_OVERRIDES.isdisjoint(data):
            return None
        for name in names:
            scalar = data.get(name)
            if type(scalar) is not int and type(scalar) is not str and type(scalar) is not UUID:
                return None
        keys.append(scalar)
    return keys


def _instance_target(schema, path):
    if type(schema) is RelatedSchema:
        if path in schema._targets:
            return schema._targets[path]
        schema = schema.base
    for index, (field, target, _) in schema._targets.items():
        if path in schema._fields[index][2][:2] or path == "pk" and field is schema._pk:
            return target
    return None


def instance_filter(schema, args, kwargs):
    """Retry a failed scalar parse with exact, already-loaded relation instances."""
    if not _INSTANCE_CHECKS.unchanged() or not _CHECKS.unchanged():
        return None
    seen = set()

    def prepare(node):
        if type(node) is models.Q and id(node) not in seen and len(seen) < 32:
            seen.add(id(node))
            attrs = vars(node)
            children = attrs.get("children")
            if (
                type(children) is list
                and type(attrs.get("connector")) is str
                and attrs["connector"] in ("AND", "OR")
                and type(attrs.get("negated")) is bool
            ):
                items = [prepare(child) for child in children]
                if any(a is not b for a, b in zip(items, children, strict=True)):
                    return models.Q(*items, _connector=attrs["connector"], _negated=attrs["negated"])
            return node
        if type(node) is not tuple or len(node) != 2 or type(node[0]) is not str:
            return node
        key, value = node
        if type(type(value)) is ModelBase:
            path = key.removesuffix("__exact")
            values = (value,)
            many = False
        elif (type(value) is list or type(value) is tuple) and value and key.endswith("__in"):
            path = key.removesuffix("__in")
            values = tuple(value)
            if not values or type(type(values[0])) is not ModelBase:
                return node
            many = True
        else:
            return node
        target = _instance_target(schema, path)
        if target is None:
            return node
        if path != key:
            suffix = key[len(path) + 2 :]
            model = object.__getattribute__(target, "__dict__").get("model")
            if type(model) is not ModelBase:
                return node
            opts = model._meta
            if suffix in opts._forward_fields_map or suffix in opts.fields_map:
                return node
        keys = _loaded_keys(values, target)
        if keys is None:
            return node
        return key, keys if many else keys[0]

    items = tuple(prepare(arg) for arg in args)
    changed = any(a is not b for a, b in zip(items, args, strict=True))
    fields = kwargs
    for key, value in kwargs.items():
        _, scalar = prepare((key, value))
        if scalar is not value:
            if fields is kwargs:
                fields = kwargs.copy()
            fields[key] = scalar
    return (items, fields) if changed or fields is not kwargs else None
