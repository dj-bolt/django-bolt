"""Await the SELECT at each level of Django's relation prefetch traversal."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Awaitable, Callable
from inspect import getattr_static
from typing import Any

from asgiref.sync import sync_to_async
from django.core.exceptions import ObjectDoesNotExist, SynchronousOnlyOperation
from django.db.models import Manager, QuerySet
from django.db.models.fields.related_descriptors import (
    ForwardManyToOneDescriptor,
    ForwardOneToOneDescriptor,
    ManyToManyDescriptor,
    ReverseManyToOneDescriptor,
    ReverseOneToOneDescriptor,
    _filter_prefetch_queryset,
)
from django.db.models.query import get_prefetcher, normalize_prefetch_lookups, prefetch_one_level

from . import _orm_transaction

Load = Callable[[QuerySet], Awaitable[None]]


class _FetchedRelation:
    """Supply Django's prefetch_one_level() with a materialized queryset."""

    def __init__(self, relation: tuple) -> None:
        self.relation = relation

    def get_prefetch_querysets(self, instances: Any, querysets: Any) -> tuple:
        return self.relation


async def _content_type(alias, *, pk=None, model=None, concrete=True):
    """Read through Django's per-database cache, including cold lookups."""
    from django.contrib.contenttypes.models import ContentType  # noqa: PLC0415

    manager = ContentType.objects.db_manager(alias)
    if model is not None:
        opts = manager._get_opts(model, concrete)
        key = opts.app_label, opts.model_name
    else:
        key = pk
    cached = manager._cache.get(alias, {}).get(key)
    if cached is not None:
        return cached
    if model is None:
        ct = await manager.aget(pk=pk)
    else:
        try:
            ct = await manager.aget(app_label=key[0], model=key[1])
        except ContentType.DoesNotExist:
            # A missing type may need to be created. Leave writes to Django.
            _orm_transaction.allow_fallback()
            return await sync_to_async(manager.get_for_model)(model, for_concrete_model=concrete)
    manager._add_to_cache(alias, ct)
    return ct


async def _generic_queries(field, parents, querysets):
    """Split GenericForeignKey targets by content type as Django does."""
    custom = {}
    for qs in querysets or ():
        ct = await _content_type(qs.db, model=qs.query.model, concrete=field.for_concrete_model)
        if ct.pk in custom:
            raise ValueError("Only one queryset is allowed for each content type.")
        custom[ct.pk] = qs

    groups = defaultdict(set)
    aliases = {}
    ct_attr = field.model._meta.get_field(field.ct_field).attname
    for parent in parents:
        type_id = getattr(parent, ct_attr)
        if type_id is not None and (key := getattr(parent, field.fk_field)) is not None:
            groups[type_id].add(key)
            aliases[type_id] = parent._state.db

    queries = []
    for type_id, ids in groups.items():
        if type_id in custom:
            qs = custom[type_id].filter(pk__in=ids)
        else:
            ct = await _content_type(aliases[type_id], pk=type_id)
            qs = ct.get_all_objects_for_this_type(pk__in=ids)
        # Django 6.1 propagates the parent's fetch mode to the targets.
        if hasattr(parents[0]._state, "fetch_mode"):
            qs = qs.fetch_mode(parents[0]._state.fetch_mode)
        queries.append(qs)
    return queries


async def _generic_level(parents, descriptor, fetcher, load, querysets):
    from django.contrib.contenttypes import fields  # noqa: PLC0415

    if type(descriptor) is fields.ReverseGenericManyToOneDescriptor:
        return fetcher.get_prefetch_querysets(parents, querysets), None
    # Django 6.1 separated the descriptor from GenericForeignKey itself.
    field = getattr(descriptor, "field", descriptor)
    if type(field) is not fields.GenericForeignKey:
        return None
    if querysets and any(type(qs) is not QuerySet for qs in querysets):
        return None
    queries = await _generic_queries(field, parents, querysets)
    if any(type(qs) is not QuerySet for qs in queries):
        return None
    # The descriptor normally evaluates all those queries synchronously.
    # An empty batch gives Django's version-specific matching functions
    # (including UUID, foreign-key and custom primary key conversions).
    relation = fetcher.get_prefetch_querysets([])
    for qs in queries:
        await load(qs)
        relation[0].extend(qs._result_cache)
    return relation, None


def _relation(descriptor, fetcher, parents, querysets):
    """Build the related query and identify any back-reference to populate.

    Reverse FK and one-to-one descriptors normally iterate the queryset
    inside get_prefetch_querysets(). Delay that iteration until after load().
    """
    if querysets and (len(querysets) != 1 or type(querysets[0]) is not QuerySet):
        return None
    kind = type(descriptor)
    if kind in (ForwardManyToOneDescriptor, ManyToManyDescriptor):
        return fetcher.get_prefetch_querysets(parents, querysets), None
    if kind is ReverseManyToOneDescriptor:
        manager = fetcher.model._default_manager
        if type(manager).get_queryset is not Manager.get_queryset or manager._queryset_class is not QuerySet:
            return None
        qs = querysets[0] if querysets else manager.get_queryset()
        qs._add_hints(instance=parents[0])
        qs = qs.using(qs._db or fetcher._db)
        field = fetcher.field
        # Django applies per-parent window limits for sliced Prefetch querysets.
        qs = _filter_prefetch_queryset(qs, field.name, parents)
        return (
            qs,
            field.get_local_related_value,
            field.get_foreign_related_value,
            False,
            field.remote_field.cache_name,
            False,
        ), field
    if kind not in (ForwardOneToOneDescriptor, ReverseOneToOneDescriptor):
        return None
    qs = querysets[0] if querysets else fetcher.get_queryset(instance=parents[0])
    if type(qs) is not QuerySet:
        return None
    qs._add_hints(instance=parents[0])
    if kind is ReverseOneToOneDescriptor:
        field = descriptor.related.field
        qs = qs.filter(**{f"{field.name}__in": parents})
        child_key, parent_key = field.get_local_related_value, field.get_foreign_related_value
        reverse = field
        cache_name = descriptor.related.cache_name
    else:
        field = descriptor.field
        if len(field.foreign_related_fields) != 1:
            return None
        child_key, parent_key = field.get_foreign_related_value, field.get_local_related_value
        qs = qs.filter(**{f"{field.target_field.attname}__in": [parent_key(p)[0] for p in parents]})
        reverse = field.remote_field
        cache_name = field.cache_name
    qs.query.clear_ordering()
    return (qs, child_key, parent_key, True, cache_name, False), reverse


def _attach(parents, relation, reverse, lookup, level):
    if reverse is not None:
        qs, child_key, parent_key, single, _, _ = relation
        by_key = {parent_key(parent): parent for parent in parents}
        for child in qs._result_cache:
            if single or not reverse.is_cached(child):
                reverse.set_cached_value(child, by_key[child_key(child)])
    return prefetch_one_level(parents, _FetchedRelation(relation), lookup, level)


async def _level(parents, descriptor, fetcher, lookup, level, load):
    try:
        querysets = lookup.get_current_querysets(level)
        if type(descriptor).__module__ == "django.contrib.contenttypes.fields":
            prepared = await _generic_level(parents, descriptor, fetcher, load, querysets)
        else:
            prepared = _relation(descriptor, fetcher, parents, querysets)
    except SynchronousOnlyOperation:
        prepared = None
    if prepared is None:
        _orm_transaction.allow_fallback()
        return await sync_to_async(prefetch_one_level)(parents, fetcher, lookup, level)
    relation, reverse = prepared
    qs = relation[0]
    if type(qs) is QuerySet:
        # An eager descriptor evaluates nested lookups before populating the
        # back-reference. A child may explicitly prefetch a different parent
        # projection. For lazy descriptors Django moves lookups to the outer walk.
        nested = qs._prefetch_related_lookups
        if nested and reverse is None:
            qs._prefetch_related_lookups = ()
            try:
                await load(qs)
            finally:
                qs._prefetch_related_lookups = nested
        else:
            await load(qs)
    elif type(qs) is not list:  # GenericForeignKey already materialized its target models.
        _orm_transaction.allow_fallback()
        return await sync_to_async(prefetch_one_level)(parents, _FetchedRelation(relation), lookup, level)
    try:
        return _attach(parents, relation, reverse, lookup, level)
    except SynchronousOnlyOperation:
        # A deferred matching key may need to load a field. Reuse the rows.
        _orm_transaction.allow_fallback()
        return await sync_to_async(_attach)(parents, relation, reverse, lookup, level)


def _cached_children(objects, attr):
    children = []
    for obj in objects:
        if attr in obj._prefetched_objects_cache:
            children.extend(obj._prefetched_objects_cache[attr])
            continue
        try:
            value = getattr(obj, attr)
        except ObjectDoesNotExist:
            continue
        if isinstance(value, list):
            children.extend(value)
        elif value is not None:
            children.append(value)
    return children


def _resolve(objects, attr, lookup, level):
    first = objects[0]
    for obj in objects:
        if not hasattr(obj, "_prefetched_objects_cache"):
            try:
                obj._prefetched_objects_cache = {}
            except (TypeError, AttributeError):
                return None  # values() and values_list() rows have no relations.
    target, _ = lookup.get_current_to_attr(level)
    fetcher, descriptor, found, cached = get_prefetcher(first, attr, target)
    if not found:
        raise AttributeError(
            f"Cannot find '{attr}' on {type(first).__name__} object, '{lookup.prefetch_through}' "
            "is an invalid parameter to prefetch_related()"
        )
    if fetcher is None and level == lookup.prefetch_through.count("__"):
        raise ValueError(
            f"'{lookup.prefetch_through}' does not resolve to an item that supports prefetching - "
            "this is an invalid parameter to prefetch_related()."
        )
    missing = [obj for obj in objects if not cached(obj)] if fetcher is not None else []
    return fetcher, descriptor, missing


async def _resolve_cold(parents, attr, lookup, level):
    # A reverse generic manager needs its content type even to construct
    # the manager. Warm a cold cache before retrying the descriptor.
    first = parents[0]
    descriptor = getattr_static(type(first), attr, None)
    if type(descriptor).__module__ == "django.contrib.contenttypes.fields":
        from django.contrib.contenttypes.fields import ReverseGenericManyToOneDescriptor  # noqa: PLC0415

        if type(descriptor) is ReverseGenericManyToOneDescriptor:
            await _content_type(first._state.db, model=first, concrete=descriptor.rel.field.for_concrete_model)
            try:
                return _resolve(parents, attr, lookup, level)
            except SynchronousOnlyOperation:
                pass
    _orm_transaction.allow_fallback()
    return await sync_to_async(_resolve)(parents, attr, lookup, level)


async def prefetch(objects: list, lookups: tuple, load: Load) -> None:
    """Walk lookups in Django order, sharing prefixes and honoring to_attr."""
    done = {}
    pending = normalize_prefetch_lookups(reversed(lookups))
    while pending:
        lookup = pending.pop()
        if lookup.prefetch_to in done:
            if lookup.queryset is not None:
                raise ValueError(
                    f"'{lookup.prefetch_to}' lookup was already seen with a different queryset. "
                    "You may need to adjust the ordering of your lookups."
                )
            continue
        parents = objects
        for level, attr in enumerate(lookup.prefetch_through.split("__")):
            if not parents:
                break
            path = lookup.get_current_prefetch_to(level)
            if path in done:
                parents = done[path]
                continue
            try:
                info = _resolve(parents, attr, lookup, level)
            except SynchronousOnlyOperation:
                info = await _resolve_cold(parents, attr, lookup, level)
            if info is None:
                break
            fetcher, descriptor, missing = info
            if missing:
                children, extra = await _level(missing, descriptor, fetcher, lookup, level, load)
                done[path] = parents = children
                if extra:
                    pending.extend(normalize_prefetch_lookups(reversed(extra), path))
            elif level < lookup.prefetch_through.count("__"):
                try:
                    parents = _cached_children(parents, attr)
                except SynchronousOnlyOperation:
                    _orm_transaction.allow_fallback()
                    parents = await sync_to_async(_cached_children)(parents, attr)
