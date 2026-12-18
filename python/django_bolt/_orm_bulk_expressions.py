"""Private bulk UPDATE operands shared by the loop builder and resolved compiler."""

from __future__ import annotations

from typing import Any

from django.db.models import Expression
from django.db.models.expressions import Col
from django.db.models.functions import Cast
from django.db.models.lookups import In

from . import _core
from ._orm_hooks import class_hooks, constants, django_hooks


class _LiteralCase(Expression):
    """For ordinary integer keys, render one simple CASE instead of resolving N When trees."""

    def __init__(self, keys: list, values: list, field: Any) -> None:
        super().__init__(output_field=field)
        self.keys = keys
        self.values = values

    def as_sql(self, compiler: Any, connection: Any) -> tuple:
        field = self.output_field
        column = connection.ops.quote_name(compiler.query.model._meta.pk.column)
        parts = [f"CASE {column}"]
        params = []
        for key, value in zip(self.keys, self.values, strict=True):
            params.append(key)
            # Match Value.as_sql() for both NULL and bound literals.
            prepared = field.get_db_prep_save(value, connection=connection)
            if prepared is None:
                parts.append("WHEN %s THEN NULL")
            else:
                parts.append("WHEN %s THEN %s")
                params.append(prepared)
        parts.append("ELSE NULL END")
        return connection.ops.unification_cast_sql(field) % " ".join(parts), params


class _LiteralCast(Cast):
    """The only child is an immutable _LiteralCase with no unresolved expressions."""

    def resolve_expression(self, *args: Any, **kwargs: Any) -> _LiteralCast:
        # The update query and its compiler both call resolve_expression().
        # No Col, F or other query-dependent children need cloning here.
        return self


class _PreparedIn(In):
    """Retain In.process_rhs() deduplication and reuse the CASE's adapted integer keys."""

    def get_prep_lookup(self) -> list:
        return self.rhs

    def get_db_prep_lookup(self, value, connection):
        # The resolved IN renderer deduplicates first. The keys already
        # have the primary key's PostgreSQL adapter, shared with CASE.
        return "%s", value

    def batch_process_rhs(self, compiler: Any, connection: Any, rhs: Any = None) -> tuple:
        keys = self.rhs if rhs is None else rhs
        return ["%s"] * len(keys), tuple(keys)


KINDS = {_LiteralCase: "LiteralCase", _LiteralCast: "Cast", _PreparedIn: "lookup"}
_IN_HOOKS = ("get_prep_lookup", "batch_process_rhs", "get_db_prep_lookup")
_IN_METHODS = ("__getattribute__", "as_sql", "as_postgresql", "process_rhs", "process_lhs", "rhs_is_direct_value")
_base = class_hooks(In, (*_IN_HOOKS, *_IN_METHODS), lookup_name="in")
IN_GUARD = (
    _core._OrmGuard(
        (
            constants(
                vars(_PreparedIn), (*_IN_METHODS, "lookup_name"), **{key: vars(_PreparedIn)[key] for key in _IN_HOOKS}
            ),
            *_base,
        )
    )
    if _base is not None
    else None
)
_CASE_GUARD = _core._OrmGuard(
    (
        constants(vars(_LiteralCase), ("as_postgresql", "resolve_expression"), as_sql=_LiteralCase.as_sql),
        constants(vars(_LiteralCast), ("as_sql", "as_postgresql"), resolve_expression=_LiteralCast.resolve_expression),
        *django_hooks((Cast, Expression), ("as_sql", "as_postgresql", "resolve_expression")).values(),
    )
)


def checked_inputs(node, data, pending):
    """Check the concrete values again before using the private renderers."""
    if type(node) is _PreparedIn:
        transforms = data.get("bilateral_transforms")
        if (
            IN_GUARD is None
            or not IN_GUARD.unchanged()
            or type(transforms) is not list
            or transforms
            or type(data.get("lhs")) is not Col
        ):
            return False
        keys = data.get("rhs")
        pending.append(data["lhs"])
    else:
        if not _CASE_GUARD.unchanged():
            return False
        if data.get("output_field") is None:
            return False
        pending.append(data["output_field"])
        if type(node) is _LiteralCast:
            sources = data.get("source_expressions")
            if type(sources) is not list or len(sources) != 1 or type(sources[0]) is not _LiteralCase:
                return False
            pending.append(sources[0])
            return True
        keys = data.get("keys")
        values = data.get("values")
        if type(values) is not list or type(keys) is not list or len(values) != len(keys):
            return False
        pending.extend(values)

    # Importing Bolt must not require psycopg for other databases.
    from psycopg.types.numeric import Int2, Int4, Int8  # noqa: PLC0415

    integer = (int, Int2, Int4, Int8)
    return type(keys) is list and bool(keys) and all(type(type(key)) is type and type(key) in integer for key in keys)
