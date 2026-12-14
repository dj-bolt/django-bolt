"""Describe Django relationship paths for the native PostgreSQL compiler.

Only table metadata is shared. Predicates, bind values, join promotion and
the choice of which joins to omit belong to the Rust plan for each query.
"""

from __future__ import annotations

from functools import lru_cache

from django.conf import settings
from django.db import models
from django.db.backends.postgresql.compiler import SQLCompiler
from django.db.models.base import ModelBase
from django.db.models.fields.reverse_related import ManyToManyRel, ManyToOneRel, OneToOneRel
from django.db.models.sql.datastructures import Join
from django.db.models.sql.query import Query

from . import _core, _orm_schema
from ._orm_hooks import constants, django_hooks

_FORWARD = (models.ForeignKey, models.OneToOneField)
_REVERSE = (ManyToOneRel, OneToOneRel)
_MANY = (models.ManyToManyField, ManyToManyRel)
_RELATIONS = _FORWARD + _REVERSE + _MANY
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
        *django_hooks(_REVERSE + (ManyToManyRel,), ("name",)).values(),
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
        self.children = tuple(graph.children)
        self.paths = tuple(graph.paths)
        self.selection = selection
        self.ordering = ordering
        self.plan = plan
        self._columns = tuple(
            (index, local) for index, table in enumerate(self.tables) for local in range(len(table._fields))
        )
        self._checks = _core._OrmGuard(tuple(graph.checks))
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
        grouped = [[] for _ in self.tables]
        for index, key in lookups:
            table, field = self._columns[index]
            grouped[table].append((field, key))
        return zip(self.tables, grouped, strict=True)

    def can_filter(self, lookups):
        return (
            _CHECKS.unchanged()
            and self._checks.unchanged()
            and all(not keys or table.can_filter(keys) for table, keys in self._lookups(lookups))
        )

    def accepts(self, lookups):
        return (
            _CHECKS.unchanged()
            and self._checks.unchanged()
            and all(
                table.accepts(keys) and all(_orm_schema._same_target(*target) for target in table._indirect)
                for table, keys in self._lookups(lookups)
            )
        )

    def changed_lookups(self, lookups):
        changed = {}
        for table, keys in self._lookups(lookups):
            if keys:
                changed.update(table.changed_lookups(keys))
        return changed


def _column(table, field):
    return next((i for i, entry in enumerate(table._fields) if entry[0] is field), None)


def _table(model):
    if type(model) is not ModelBase:
        return None
    # Related models don't contribute their default ordering to the graph.
    return _orm_schema.schema_for(model) or _orm_schema._schema(model, bool(settings.USE_TZ), True)


class _Graph:
    def __init__(self, base):
        self.tables = [base]
        self.paths = {}
        self.links = []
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
        if reverse:
            left, right = right, left
        self.checks.append(constants(vars(field), _METHODS, remote_field=field.remote_field))
        self.links.append((path, parent, left, right, reverse, reverse and not field.unique, child.plan))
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
        self.checks.append(constants(vars(remote), _METHODS[:-1], field=field, model=remote.model))
        if type(field) is models.ManyToManyField:
            # Django's automatic through table has exactly two foreign keys,
            # in declaration order. A custom through model can redefine either.
            if type(remote) is not ManyToManyRel:
                return None
            through = _table(remote.through)
            if through is None or remote.through._meta.auto_created is not field.model or len(through._targets) != 2:
                return None
            self.checks.extend(
                (
                    constants(vars(field), _METHODS, remote_field=remote),
                    constants(vars(remote), through=remote.through, through_fields=None),
                )
            )
            first, second = through._targets.values()
            if reverse:
                first, second = second, first
            parent = self.add("", parent, first[0], True, through)
            if parent is None:
                return None
            field = second[0]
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
            if relation.name != name or (parent := self.join(parent, prefix, relation)) is None:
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
def _build(base, paths, selection, ordering):
    if not _CHECKS.unchanged():
        return None
    graph = _Graph(base)
    for path in paths:
        if not graph.resolve(path):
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


def for_fields(schema, keys):
    base, paths, selection, ordering = _parts(schema)
    added = tuple(
        dict.fromkeys(
            key.removeprefix("-").rsplit("__", 1)[0] for key in keys if type(key) is str and 0 < key.count("__") <= 64
        )
    )
    if not added or all(path in paths for path in added):
        return None
    return _build(base, paths + added, selection, ordering)


def filter_keys(args, kwargs):
    """Inspect only exact Q trees already accepted by the native parser."""

    def visit(nodes, depth):
        if depth < 32:
            for node in nodes:
                if type(node) is tuple and len(node) == 2:
                    yield node[0]
                elif type(node) is models.Q and type(children := vars(node).get("children")) is list:
                    yield from visit(children, depth + 1)

    yield from kwargs
    yield from visit(args, 0)


def ordered_schema_for(model):
    if type(model) is not ModelBase:
        return None
    base = _orm_schema._schema(model, bool(settings.USE_TZ), True)
    if base is None:
        return None
    paths = tuple(key.removeprefix("-").rsplit("__", 1)[0] for key in base._ordering if 0 < key.count("__") <= 64)
    return _build(base, paths, (), base._ordering) if paths else None


def clear():
    _build.cache_clear()
