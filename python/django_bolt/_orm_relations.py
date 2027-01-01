"""Describe Django relationship paths for the native PostgreSQL compiler.

Only table metadata is shared. Predicates, bind values, join promotion and
the choice of which joins to omit belong to the Rust plan for each query.
"""

from __future__ import annotations

from functools import lru_cache
from types import FunctionType
from uuid import UUID

from django.conf import settings
from django.db import models
from django.db.backends.postgresql.compiler import SQLCompiler
from django.db.models.base import ModelBase
from django.db.models.fields import composite, related_lookups
from django.db.models.fields.related_descriptors import ForeignKeyDeferredAttribute
from django.db.models.fields.reverse_related import ForeignObjectRel, ManyToManyRel, ManyToOneRel, OneToOneRel
from django.db.models.options import Options
from django.db.models.query_utils import DeferredAttribute, PathInfo
from django.db.models.sql.datastructures import Join
from django.db.models.sql.query import Query
from django.utils import tree
from django.utils.functional import cached_property

from . import _core, _orm_schema
from ._orm_hooks import constants, django_hooks, original, stock, through_accessors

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
        constants(Query, max_depth=5),
    )
)


def single_pair(items, left, right):
    """Match the two sides of a single-column join without calling custom equality."""
    return (
        type(items) is tuple
        and len(items) == 1
        and type(pair := items[0]) is tuple
        and len(pair) == 2
        and pair[0] is left
        and pair[1] is right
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
        "selected",
        "selection",
        "tables",
    )

    def __init__(self, graph, plan, selection, ordering):
        self.names = graph.tables[0].names
        self.base = graph.tables[0]
        self.tables = tuple(graph.tables)
        # Several SQL aliases may share one schema and the same live hooks.
        # Check Django and each shared field class once per statement.
        # Every table still checks its columns, lookups and targets.
        covered = set()
        self._schemas = tuple((table, table.graph_guard(covered)) for table in dict.fromkeys(self.tables))
        self.children = tuple(graph.children)
        self.paths = tuple(graph.paths)
        self.selected = tuple(graph.selected)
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

    def resolves_fields(self):
        return all(table.resolves_fields() for table, _ in self._schemas)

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
        for table, guard in self._schemas:
            if not table.accepts(grouped.get(table, ()), guard):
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
    if not through.accepts(()) or (selectors := through_accessors(field, remote)) is None:
        return None
    forward, reverse = selectors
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
        if parent and not reverse and not field.null and not field.db_constraint:
            # The target can be missing. Django keeps an outer join if the parent had one when it added this join.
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

    def trimmed_targets(self):
        """Django allocates FK aliases even for a local *_id comparison."""
        if not any(link[5] for link in self.links):
            return ()
        joined = {(parent, left) for _, parent, left, _, reverse, *_ in self.links if not reverse}
        offset = 0
        targets = []
        for index, table in enumerate(self.tables):
            for column, (field, expected, _) in table._targets.items():
                if (index, column) in joined:
                    continue
                resolved = _orm_schema._target(field)
                if resolved is None or resolved[0] is not expected:
                    return None
                opts = resolved[1]
                target = opts["db_table"]
                self.checks.append(constants(opts, db_table=target))
                targets.append((offset + column, target))
            offset += len(table._fields)
        return targets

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
    if (trimmed := graph.trimmed_targets()) is None:
        return None
    try:
        plan = base.plan.join_graph(graph.links, graph.selected, ordering, trimmed)
    except UnicodeEncodeError:
        return None
    return RelatedSchema(graph, plan, selection, ordering) if plan is not None else None


def edge(field, parent):
    """Return the name, the target table and the two columns of a relation of ``parent``."""
    cls = type(field)
    if cls in _REVERSE:
        # The foreign key belongs to the joined table.
        key = field.field
        if type(key) not in _FORWARD or (table := _table(key.model)) is None:
            return None
        i, name = table._checks.position(key), field.name
        if i not in table._targets or type(name) is not str or key.remote_field is not field:
            return None
        if (live := _orm_schema._target(key)) is None or live[0] is not table._targets[i][1]:
            return None
        if live[1]["model"] is not parent._model or (j := parent._checks.position(live[0])) is None:
            return None
        return name, table, (live[0], key), (parent._fields[j][2][2], table._fields[i][2][2])
    if (i := parent._checks.position(field)) not in parent._targets:
        return None
    column = parent._fields[i][2]
    if (live := _orm_schema._target(field)) is None or live[0] is not parent._targets[i][1]:
        return None
    if (table := _table(live[1]["model"])) is None or (j := table._checks.position(live[0])) is None:
        return None
    return column[0], table, (field, live[0]), (column[2], table._fields[j][2][2])


class Links:
    """Follow the tables between two models. Only the many-to-many field has a public name."""

    __slots__ = ("through",)

    def __init__(self):
        self.through = {}

    def path(self, alias, field, parent, prefix, name, source, table):
        """Return the path of this alias. It is empty for a table between two models."""
        if (link := self.through.get(parent)) is not None:
            return link[0] if link[1] is field else None
        if not name.endswith("+"):
            return prefix + name
        # This is the automatic table of a many-to-many field.
        if type(field) is not ManyToOneRel or type(meta := vars(table._model).get("_meta")) is not Options:
            return None
        if type(owner := vars(meta).get("auto_created")) is not ModelBase:
            return None
        for many in owner._meta.local_many_to_many:
            if type(many) is not models.ManyToManyField or type(remote := many.remote_field) is not ManyToManyRel:
                continue
            if remote.through is not table._model or (pair := _through_fields(many, table, [])) is None:
                continue
            first, second = pair
            if field.field is first and source._model is many.model:
                name = many.name
            elif field.field is second and source._model is remote.model:
                name, second = remote.name, first
            else:
                return None
            if type(name) is not str or name.endswith("+"):
                return None
            self.through[alias] = prefix + name, second
            return ""
        return None

    def binding(self, alias, field, path, table, nullable):
        """Describe the columns of one table for the filter reader."""
        if path:
            columns = path + "__", table._checks, table._targets, nullable
            return (*columns, None, field) if type(field) in _REVERSE else columns
        name, second = self.through[alias]
        return "", table._checks, table._targets, nullable, {table._checks.position(second): name}


def forward_tables(schema):
    """Return the prefix and the schema of each table that has at most one row per base row."""
    if type(schema) is not RelatedSchema:
        return [("", schema)]
    tables = [("", schema.base)]
    if len(schema.paths) + 1 != len(schema.tables):
        # A many-to-many relation also joins the table between the two models.
        return tables
    forward = {""}
    for path, table in zip(schema.paths, schema.tables[1:], strict=True):
        parent, _, name = path.rpartition("__")
        if parent not in forward:
            continue
        source = next(source for prefix, source in tables if prefix == (parent and parent + "__"))
        if type(source._model._meta._forward_fields_map.get(name)) in _FORWARD:
            forward.add(path)
            tables.append((path + "__", table))
    return tables


def existing(base, paths, fields):
    """Bind preexisting paths before any joins added by select_related()."""
    selection = () if fields is None else fields or None
    schema = _build(base, paths, selection, None)
    if (
        type(schema) is not RelatedSchema
        or schema.paths[: len(paths)] != paths
        or len({table._table for table in schema.tables}) != len(schema.tables)
    ):
        return None
    return schema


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
            tree.Node,
            ("__new__", "__getattribute__"),
            __init__=tree.Node.__init__
            if type(vars(tree.Node).get("__init__")) is FunctionType and tree.Node.__init__.__globals__ is vars(tree)
            else None,
        ),
        *django_hooks((Query,), ("resolve_lookup_value", "check_related_objects", "check_query_object_type")).values(),
        constants(DeferredAttribute, ("__set__", "__delete__")),
        constants(
            vars(related_lookups),
            get_normalized_value=related_lookups.get_normalized_value
            if stock("get_normalized_value", related_lookups.get_normalized_value)
            else None,
        ),
    )
)
# A ForeignKey or OneToOneField can itself be the primary key. Its raw
# attname is a data descriptor, so even a loaded value goes through __get__.
_FK_KEY_CHECKS = _core._OrmGuard(
    (
        constants(
            ForeignKeyDeferredAttribute,
            ("__get__", "__delete__", "__getattribute__", "field"),
            __set__=original(ForeignKeyDeferredAttribute, "__set__"),
        ),
        constants(DeferredAttribute, ("__getattribute__", "field"), __get__=original(DeferredAttribute, "__get__")),
    )
)


def _loaded_name(field, model):
    name = object.__getattribute__(field, "__dict__").get("attname")
    expected = DeferredAttribute
    if type(field) is models.ForeignKey or type(field) is models.OneToOneField:
        if not _FK_KEY_CHECKS.unchanged():
            return None
        expected = ForeignKeyDeferredAttribute
    if (
        type(name) is not str
        or type(descriptor := vars(model).get(name)) is not expected
        or vars(descriptor).get("field") is not field
    ):
        return None
    return name


def _loaded_keys(values, target, model):
    if (
        type(model) is not ModelBase
        or model.__bases__ != (models.Model,)
        or not _INSTANCE_OVERRIDES.isdisjoint(vars(model))
        or (opts := _orm_schema._options(model)) is None
    ):
        return None
    return _loaded_scalars(values, target, model, opts)


def _loaded_scalars(values, target, model, opts):
    names = []
    fields = (target,) if target is opts["pk"] else (opts["pk"], target)
    for field in fields:
        if (name := _loaded_name(field, model)) is None:
            return None
        names.append(name)
    keys = []
    for value in values:
        if type(value) is not model:
            # RelatedIn normalizes each item separately. Keep scalar keys in
            # their original positions for the normal field parser to validate.
            if value is None or type(value) is int or type(value) is str or type(value) is UUID:
                keys.append(value)
                continue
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


_ASSIGNMENT_CHECKS = _core._OrmGuard(
    (
        *django_hooks((models.Model,), ("prepare_database_save",)).values(),
        *django_hooks(_REVERSE, ("get_related_field", "field_name", "model")).values(),
        *django_hooks((Options,), ("get_field", "__getattribute__")).values(),
    )
)


def _parent_link_target(field, model):
    """Recognize a child whose local, loaded key is its parent link."""
    if type(meta := vars(model).get("_meta")) is not Options:
        return None
    opts = vars(meta)
    if (
        opts.get("model") is not model
        or opts.get("proxy") is not False
        or type(parents := opts.get("parents")) is not dict
        or len(parents) != 1
        or type(pk := opts.get("pk")) is not models.OneToOneField
    ):
        return None
    parent = next(iter(parents))
    if (
        type(parent) is not ModelBase
        or model.__bases__ != (parent,)
        or parent.__bases__ != (models.Model,)
        or parents[parent] is not pk
        or not _INSTANCE_OVERRIDES.isdisjoint(vars(model))
        or not _INSTANCE_OVERRIDES.isdisjoint(vars(parent))
        or "prepare_database_save" in vars(parent)
        or type(rel := vars(field).get("remote_field")) is not type(field).rel_class
        or vars(rel).get("model") is not model
        or type(names := vars(field).get("to_fields")) not in (list, tuple)
        or len(names) != 1
        or (names[0] is not None and (type(names[0]) is not str or names[0] != vars(pk).get("name")))
    ):
        return None
    return pk, opts


def loaded_assignment(field, value):
    """Mirror Model.prepare_database_save() only for an already-loaded scalar key."""
    model = type(value)
    if (
        (type(field) is not models.ForeignKey and type(field) is not models.OneToOneField)
        or type(model) is not ModelBase
        or not _INSTANCE_CHECKS.unchanged()
        or not _ASSIGNMENT_CHECKS.unchanged()
        or not _CHECKS.unchanged()
        or "prepare_database_save" in vars(model)
    ):
        return None
    if (resolved := _orm_schema._target(field)) is not None:
        target, options = resolved
        keys = _loaded_keys((value,), target, model)
    elif (resolved := _parent_link_target(field, model)) is not None:
        target, options = resolved
        keys = _loaded_scalars((value,), target, model, options)
    else:
        return None
    remote = vars(vars(field)["remote_field"])
    name = remote.get("field_name")
    columns = options.get("_forward_fields_map")
    if (
        options["model"] is not model
        or "get_related_field" in remote
        or "get_field" in options
        or type(name) is not str
        or type(target_name := vars(target).get("name")) is not str
        or target_name != name
        or (columns is not None and (type(columns) is not dict or columns.get(name) is not target))
        or keys is None
        or "prepare_database_save" in vars(value)
    ):
        return None
    return keys[0]


def _composite_guard():
    descriptor = composite.CompositeAttribute
    fields = vars(models.CompositePrimaryKey).get("fields")
    if type(fields) is not cached_property or not stock("fields", fields.func):
        return None
    return _core._OrmGuard(
        (
            constants(
                vars(descriptor),
                ("__getattr__", "__getattribute__", "field"),
                __get__=original(descriptor, "__get__"),
                attnames=original(descriptor, "attnames", property),
            ),
            constants(models.CompositePrimaryKey, fields=fields, descriptor_class=descriptor),
            constants(vars(fields), func=fields.func),
            *django_hooks((models.ForeignObject, ForeignObjectRel), ("path_infos", "get_path_info")).values(),
        )
    )


_COMPOSITE_CHECKS = _composite_guard()


def _key_field(field):
    cls = type(field)
    return cls is models.AutoField or (type(cls) is type and (cls in _orm_schema._KINDS or cls in _FORWARD))


def _composite_keys(model, opts, sources, targets, values, many):
    """Normalize loaded instances without evaluating a composite descriptor."""
    if _COMPOSITE_CHECKS is None or not _COMPOSITE_CHECKS.unchanged():
        return None
    for base in model.__mro__:
        if base is models.Model:
            break
        if type(base) is not ModelBase or not _INSTANCE_OVERRIDES.isdisjoint(vars(base)):
            return None
        if base is not model and (
            type(parent := vars(base).get("_meta")) is not Options or vars(parent).get("abstract") is not True
        ):
            return None
    else:
        return None
    pk = opts["pk"]
    attrs = vars(pk)
    if (
        type(descriptor := vars(model).get("pk")) is not composite.CompositeAttribute
        or vars(descriptor).get("field") is not pk
        or type(parts := attrs.get("field_names")) is not tuple
        or not all(type(part) is str for part in parts)
    ):
        return None
    mapping = opts.get("_forward_fields_map")
    if mapping is None:
        # Options invalidates the map when applications change. The model
        # has no concrete parents or private fields, so its local columns
        # contain every possible PK component, including FK attnames.
        mapping = {}
        for field in opts["local_fields"]:
            if _key_field(field):
                data = vars(field)
                for key in ("name", "attname"):
                    if type(name := data.get(key)) is str:
                        mapping[name] = field
    elif type(mapping) is not dict:
        return None
    fields = tuple(mapping.get(part) for part in parts)
    cached = attrs.get("fields", fields)
    if (
        type(cached) is not tuple
        or len(cached) != len(fields)
        or any(a is not b for a, b in zip(cached, fields, strict=True))
    ):
        return None
    # A reverse ForeignObjectRel points at the whole PK. Django flattens
    # that target, while a forward relation retains its to_fields order.
    if len(targets) == 1 and targets[0] is pk:
        targets = fields
    if len(sources) != len(targets) or any(a is not b for a, b in zip(sources, targets, strict=True)):
        return None
    names = []
    for field in (*fields, *targets):
        if (
            not _key_field(field)
            or vars(field).get("model") is not model
            or (name := _loaded_name(field, model)) is None
        ):
            return None
        names.append(name)
    rows = []
    for obj in values:
        data = object.__getattribute__(obj, "__dict__")
        if type(data) is not dict or "_meta" in data or not _INSTANCE_OVERRIDES.isdisjoint(data):
            return None
        # Check every PK component even when the relation refers to a
        # different unique tuple. Django requires a set PK in both cases.
        row = tuple(data.get(name) for name in names)
        if any(type(value) is not int and type(value) is not str and type(value) is not UUID for value in row):
            return None
        rows.append(row[len(fields) :])
    return tuple(rows) if many else rows[0]


def loaded_tuple_keys(lhs, rhs, *, many):
    """Read composite lookup values in the ForeignObject's declared target order."""
    values = rhs if many else (rhs,)
    if (
        type(values) not in (list, tuple)
        or not values
        or type(model := type(values[0])) is not ModelBase
        or not _INSTANCE_CHECKS.unchanged()
        or not _CHECKS.unchanged()
        or any(type(item) is not model for item in values)
    ):
        return None
    data = vars(lhs)
    if (
        type(data) is not dict
        or type(field := data.get("output_field")) not in (models.ForeignObject, ForeignObjectRel)
        or type(paths := vars(field).get("path_infos")) is not list
        or len(paths) != 1
        or type(path := paths[0]) is not PathInfo
        or path.join_field is not field
        or path.to_opts is not vars(model).get("_meta")
        or type(sources := data.get("sources")) is not tuple
        or type(path.target_fields) is not tuple
        or not sources
    ):
        return None
    opts = _orm_schema._options(model)
    if opts is None:
        return None
    if type(opts["pk"]) is models.CompositePrimaryKey:
        return _composite_keys(model, opts, sources, path.target_fields, values, many)
    if type(field) is not models.ForeignObject or len(path.target_fields) != len(sources):
        return None
    columns = []
    for source, target in zip(sources, path.target_fields, strict=True):
        if source is not target or not _key_field(source) or (keys := _loaded_keys(values, target, model)) is None:
            return None
        columns.append(keys)
    rows = tuple(zip(*columns, strict=True))
    return rows if many else rows[0]


def many_filter(schema, path, column, owner, value):
    """Validate a manager's pending relation__field equality without applying it."""
    # One relation name must lead to two foreign keys via a single through table.
    graph = for_fields(schema, (path,))
    if (
        type(graph) is not RelatedSchema
        or len(graph.tables) != 3
        or graph.tables[-1]._model is not type(owner)
        or not graph.resolves_fields()
        or not graph.accepts(())
        or (target := graph._targets.get(path)) is None
        or type(key := vars(target).get("name")) is not str
        or key != column
        or (index := _column(graph.tables[-1], target)) is None
        or not graph.tables[-1].can_filter(((index, "exact"),))
    ):
        return False
    keys = _loaded_keys((owner,), target, type(owner))
    return keys is not None and type(keys[0]) is type(value) and keys[0] == value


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
                and attrs["connector"] in ("AND", "OR", "XOR")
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
            model = type(value)
            path = key.removesuffix("__exact")
            values = (value,)
            many = False
        elif (type(value) is list or type(value) is tuple) and value and key.endswith("__in"):
            path = key.removesuffix("__in")
            values = tuple(value)
            model = next((type(item) for item in values if type(type(item)) is ModelBase), None)
            if model is None:
                return node
            many = True
        else:
            return node
        target = _instance_target(schema, path)
        if target is None:
            return node
        if path != key:
            suffix = key[len(path) + 2 :]
            if object.__getattribute__(target, "__dict__").get("model") is not model:
                return node
            opts = model._meta
            if suffix in opts._forward_fields_map or suffix in opts.fields_map:
                return node
        keys = _loaded_keys(values, target, model)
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
