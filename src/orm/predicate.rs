//! Read Django filters without resolving expressions or consuming iterators.

use super::annotations::{
    ALIAS, Annotations, Comparison, Input as ComparisonInput, Right, split_lookup,
};
use super::expressions::Expression;
use super::having;
use super::joins::JoinStep;
use super::operand::{Operand, Pattern, Rhs, Snapshot};
use super::plan::{Connector, Kind, Op, Predicate, Schema, Select};
use super::query::{Existence, Subquery};
use super::scope;
use super::temporal::{Transform, YearBound};
use super::value::{Scalar, string};
use ahash::AHashSet;
use pyo3::exceptions::PyIndexError;
use pyo3::intern;
use pyo3::prelude::*;
use pyo3::sync::critical_section::with_critical_section;
use pyo3::types::{PyBool, PyDict, PyInt, PyList, PyRange, PySet, PyString, PyTuple, PyType};
use std::sync::Arc;

const LOOKUPS: &[(&str, Op)] = &[
    ("exact", Op::Eq),
    ("gt", Op::Gt),
    ("gte", Op::Gte),
    ("lt", Op::Lt),
    ("lte", Op::Lte),
    ("in", Op::In),
    ("range", Op::Range),
    ("isnull", Op::IsNull),
    ("startswith", Op::StartsWith),
    ("contains", Op::Contains),
    ("endswith", Op::EndsWith),
    ("iexact", Op::IExact),
    ("istartswith", Op::IStartsWith),
    ("icontains", Op::IContains),
    ("iendswith", Op::IEndsWith),
    ("regex", Op::Regex),
    ("iregex", Op::IRegex),
];

// Without the GIL a writer can replace a list between two iterator steps.
// Copy its references under one lock, then release the lock before reading nested Qs.
fn list_items<'py>(list: &Bound<'py, PyList>) -> impl ExactSizeIterator<Item = Bound<'py, PyAny>> {
    #[cfg(Py_GIL_DISABLED)]
    {
        with_critical_section(list, || list.iter().collect::<Vec<_>>()).into_iter()
    }
    #[cfg(not(Py_GIL_DISABLED))]
    {
        list.iter()
    }
}

/// The reader of a replayed operation.
#[derive(Clone, Copy, PartialEq, Eq)]
pub(super) enum Source {
    Django,
    /// A new plan with the aliases of a subquery. It keeps the checked operands.
    Plan,
}

enum Input {
    Expression(Arc<Expression>, Py<PyTuple>),
    Subquery(Py<Subquery>),
    One(Scalar),
    List(Vec<Scalar>),
    Tuple(Vec<Scalar>),
}

impl Input {
    fn read(kind: Kind, op: Op, value: &Bound<'_, PyAny>) -> Option<Self> {
        match op {
            Op::In | Op::Range if kind != Kind::Other => {
                let read = |item: Bound<'_, PyAny>| Scalar::read(kind, &item);
                if let Ok(list) = value.cast_exact::<PyList>() {
                    Some(Self::List(
                        list_items(list).map(read).collect::<Option<_>>()?,
                    ))
                } else if let Ok(range) = value.cast_exact::<PyRange>() {
                    // A range can describe more values than PostgreSQL can bind.
                    if range.len().ok()? > u16::MAX as usize {
                        return None;
                    }
                    let items = range
                        .try_iter()
                        .ok()?
                        .map(|item| read(item.ok()?))
                        .collect::<Option<_>>()?;
                    Some(Self::Tuple(items))
                } else {
                    let tuple = value.cast_exact::<PyTuple>().ok()?;
                    Some(Self::Tuple(tuple.iter().map(read).collect::<Option<_>>()?))
                }
            }
            Op::IsNull => Some(Self::One(Scalar::read(Kind::Bool, value)?)),
            _ => Some(Self::One(Scalar::read(kind, value)?)),
        }
    }

    fn values(&self) -> &[Scalar] {
        match self {
            Self::Subquery(_) | Self::Expression(..) => &[],
            Self::One(v) => std::slice::from_ref(v),
            Self::List(v) | Self::Tuple(v) => v,
        }
    }

    fn replay<'py>(&self, py: Python<'py>, source: Source) -> PyResult<Bound<'py, PyAny>> {
        if let Self::Subquery(operand) = self {
            return match source {
                Source::Django => operand.bind(py).get().replay(py),
                Source::Plan => Ok(operand.bind(py).clone().into_any()),
            };
        }
        if let Self::Expression(_, tree) = self {
            return Ok(Bound::new(
                py,
                Snapshot {
                    tree: tree.clone_ref(py),
                },
            )?
            .into_any());
        }
        if let Self::One(v) = self {
            return v.python(py);
        }
        let values = self
            .values()
            .iter()
            .map(|v| v.python(py))
            .collect::<PyResult<Vec<_>>>()?;
        if matches!(self, Self::List(_)) {
            Ok(PyList::new(py, values)?.into_any())
        } else {
            Ok(PyTuple::new(py, values)?.into_any())
        }
    }
}

struct Leaf {
    key: String,
    input: Input,
    kind: Kind,
    op: Op,
}

#[derive(Default)]
struct AliasInputs {
    split: having::Split,
    operands: bool,
    fields: u64,
    lookups: Vec<(Kind, &'static str)>,
    /// The lookups that a caller built without a key.
    conditions: Vec<&'static str>,
    needs: u8,
}

// Python sequence indices never exceed isize::MAX. Reserve the top
// indices for PostgreSQL transform parameters external to the user's input.
const TRUNCATE_SECOND: usize = usize::MAX;
const CURRENT_ZONE: usize = usize::MAX - 1;
/// The ends of a year. Django calculates them for each compilation.
const YEARS: usize = CURRENT_ZONE - YearBound::COUNT;
/// Django binds the numbers of its XOR expansion. These parameters belong to
/// no input, so the last indices of a filter name the numbers 0 to 2.
const NUMBERS: usize = usize::MAX - 2;
/// Django binds False in place of an EXISTS without rows.
pub(super) const NEVER: usize = usize::MAX - 3;

/// Name a parameter that contains a small number.
pub(super) const fn number(value: usize) -> usize {
    NUMBERS + value
}

/// A bind points to one original scalar. IN can omit nulls and duplicates.
/// Keep all the inputs so replay needs no reference to a mutable Python object.
#[derive(Default)]
struct Inputs {
    leaves: Vec<Leaf>,
    binds: Vec<(usize, usize)>,
    lookups: Vec<(usize, &'static str)>,
    aliases: Option<Box<AliasInputs>>,
    check_join_guards: bool,
}

impl Inputs {
    fn test(
        &mut self,
        schema: &Schema,
        annotations: Option<&Annotations>,
        key: String,
        value: &Bound<'_, PyAny>,
        negated: bool,
    ) -> Option<Predicate> {
        let alias = annotations.and_then(|a| {
            let (field, lookup) = if let Some(field) = a.find(&key) {
                (field, "exact")
            } else {
                let (name, suffix) = split_lookup(&key)?;
                (a.find(name)?, suffix)
            };
            Some((field, lookup, a.get(field)?))
        });
        let (field, suffix, kind, relation, nullable, lookup_field) =
            if let Some((field, suffix, item)) = alias {
                let (kind, target) = item.lookup_target(schema)?;
                self.aliases.get_or_insert_with(Default::default).fields |= 1 << (field - ALIAS);
                // Django resolves an annotation before building a model
                // lookup, so negation never adds a column null guard here.
                (field, suffix, kind, false, false, target)
            } else {
                let (field, suffix, owner) = if let Some(joins) = &schema.joins {
                    if let Some(field) = schema.find(&key) {
                        // A related field can have the same name as a lookup.
                        (field, "exact", joins.lookup(&key))
                    } else {
                        // Resolve the longest matching column before handling
                        // a possible cast, extract and lookup on its value.
                        key.rmatch_indices("__").take(3).find_map(|(end, _)| {
                            let name = &key[..end];
                            Some((schema.find(name)?, &key[end + 2..], joins.lookup(name)))
                        })?
                    }
                } else {
                    let (name, suffix) = key.split_once("__").unwrap_or((&key, "exact"));
                    (schema.find(name)?, suffix, None)
                };
                let attr = &schema.fields[field];
                let relation = owner.is_some() || attr.name != attr.attname;
                (
                    field,
                    suffix,
                    attr.kind,
                    relation,
                    attr.nullable,
                    Some(owner.unwrap_or(field)),
                )
            };
        // Only a negated, non-null column reached over a nullable path
        // depends on the join types established by previous filters.
        if negated
            && nullable
            && schema
                .joins
                .as_ref()
                .is_some_and(|joins| !joins.field_nullable(field))
        {
            self.check_join_guards = true;
        }
        let (lookup, mut op, kind, mut transform) =
            if let Some(&(lookup, op)) = LOOKUPS.iter().find(|(name, _)| *name == suffix) {
                (lookup, op, kind, None)
            } else {
                if relation || field >= ALIAS {
                    return None;
                }
                let (transform, output, suffix) =
                    Transform::parse(kind, suffix, field, &mut self.lookups)?;
                let &(lookup, op) = LOOKUPS.iter().find(|(name, _)| *name == suffix)?;
                (lookup, op, output, Some(transform))
            };
        // Django decides if a value is null when it compiles the query.
        if (op == Op::IsNull || value.is_none())
            && alias.is_some_and(|(_, _, item)| item.is_literal())
        {
            return None;
        }
        // PostgreSQL casts the column to text for these lookups. Django
        // leaves their RHS alone, even on an integer or temporal column.
        let input_kind = if field < ALIAS
            && !relation
            && kind != Kind::Other
            && matches!(
                op,
                Op::IExact
                    | Op::Contains
                    | Op::IContains
                    | Op::StartsWith
                    | Op::IStartsWith
                    | Op::EndsWith
                    | Op::IEndsWith
                    | Op::Regex
                    | Op::IRegex
            ) {
            Kind::Text
        } else if field >= ALIAS && kind == Kind::Float && value.is_exact_instance_of::<PyInt>() {
            Kind::Int8
        } else {
            kind
        };
        let Some(input) = Input::read(input_kind, op, value) else {
            if let Ok(subquery) = value.cast_exact::<Subquery>() {
                let inner = subquery.get();
                if transform.is_some()
                    || field >= ALIAS
                    || relation && !matches!(op, Op::In | Op::Eq)
                    || inner.form.operator() != Some(op)
                    || kind == Kind::Other
                    || scope::paths(&inner.statement.sql, schema)? != 0
                {
                    return None;
                }
                let target = lookup_field?;
                self.lookups.push((target, lookup));
                if negated && nullable {
                    self.lookups.push((target, "isnull"));
                }
                let leaf = self.leaves.len();
                self.leaves.push(Leaf {
                    key,
                    input: Input::Subquery(subquery.clone().unbind()),
                    kind,
                    op,
                });
                let start = self.binds.len();
                if inner.statement.sql.is_empty() {
                    // A provably empty RHS behaves like an empty IN list.
                    return Some(Predicate::Test {
                        field,
                        transform: None,
                        op: Op::In,
                        values: start..start,
                        guard: true,
                    });
                }
                self.binds
                    .extend((0..inner.statement.binds.len()).map(|i| (leaf, i)));
                return Some(Predicate::Comparison(Box::new(Operand {
                    field,
                    operator: op.comparison().unwrap_or(" IN "),
                    pattern: None,
                    rhs: Rhs::Subquery(inner.statement.clone()),
                    values: start..self.binds.len(),
                    guard: true,
                })));
            }
            if transform.is_some() {
                return None;
            }
            let snapshot = value.cast_exact::<Snapshot>().ok()?;
            if field < ALIAS
                && let Some(rhs) = snapshot.get().correlated(schema, value.py())
            {
                let guard = negated && nullable;
                return self.correlated(key, field, kind, (lookup, op), rhs, lookup_field?, guard);
            }
            if relation {
                return None;
            }
            let empty = Annotations::default();
            let comparison = annotations.unwrap_or(&empty).comparison(
                schema,
                &key,
                ComparisonInput::Expression(snapshot.get().tree.bind(value.py())),
                0,
            )?;
            return self.expression(schema, comparison, op, negated);
        };
        let leaf = self.leaves.len();
        let start = self.binds.len();
        let year = match (&mut transform, &input) {
            (Some(extract), Input::One(Scalar::Int(year))) => extract.year(op, *year)?,
            _ => None,
        };
        if let Some(extract) = transform {
            if extract.truncate_seconds() {
                self.binds.push((leaf, TRUNCATE_SECOND));
            }
            if extract.zone {
                self.binds.push((leaf, CURRENT_ZONE));
            }
        }
        let mut check_lookup = |lookup| {
            if let Some(target) = lookup_field {
                self.lookups.push((target, lookup));
            } else {
                self.aliases.as_mut().unwrap().lookups.push((kind, lookup));
            }
        };
        check_lookup(lookup);
        match (&input, op) {
            _ if let Some((test, first, last)) = year => {
                op = test;
                self.binds.push((leaf, YEARS + first.index()));
                self.binds
                    .extend(last.map(|last| (leaf, YEARS + last.index())));
            }
            (Input::One(Scalar::Null), Op::Eq | Op::IExact) if !relation || op == Op::Eq => {
                check_lookup("isnull");
                op = Op::IsNull;
            }
            (Input::One(Scalar::Null), _) => return None,
            (Input::One(Scalar::Bool(b)), Op::IsNull) => {
                op = if *b { Op::IsNull } else { Op::IsNotNull };
            }
            (Input::One(Scalar::Bool(b)), Op::Eq) if !relation => {
                op = if *b { Op::True } else { Op::False };
            }
            (_, Op::In) => {
                let mut seen = AHashSet::new();
                let zoned = input
                    .values()
                    .iter()
                    .any(|item| matches!(item, Scalar::Zoned(_)));
                let objects = if kind == Kind::Decimal || zoned {
                    Some(PySet::empty(value.py()).ok()?)
                } else {
                    seen.reserve(input.values().len());
                    None
                };
                self.binds.reserve(input.values().len());
                for (i, item) in input.values().iter().enumerate() {
                    if *item == Scalar::Null {
                        // Django 6.1 excludes NULLs when the caller listed None.
                        if negated && nullable && schema.features.exclude_null_in {
                            op = Op::InOrNull;
                        }
                        continue;
                    }
                    // Match Decimal equality without rounding or losing the first scale.
                    // Two datetimes in different time zones can also be equal.
                    if let Some(set) = &objects {
                        let previous = set.len();
                        set.add(item.bind(kind, &PyTuple::empty(value.py())).ok()?)
                            .ok()?;
                        if set.len() != previous {
                            self.binds.push((leaf, i));
                        }
                        continue;
                    }
                    // Python compares both signs of zero as equal. Keep the first sign.
                    let key = if *item == Scalar::Float((-0.0f64).to_bits()) {
                        &Scalar::Float(0)
                    } else {
                        item
                    };
                    if seen.insert(key) {
                        self.binds.push((leaf, i));
                    }
                }
            }
            (_, Op::Range) => {
                if relation || input.values().len() != 2 {
                    return None;
                }
                self.binds.extend([(leaf, 0), (leaf, 1)]);
            }
            (_, Op::Eq | Op::Gt | Op::Gte | Op::Lt | Op::Lte) => self.binds.push((leaf, 0)),
            (_, _) if input_kind.is_text() && !relation => self.binds.push((leaf, 0)),
            _ => return None,
        }
        if negated && nullable && !matches!(op, Op::IsNull | Op::IsNotNull) {
            check_lookup("isnull");
        }
        self.leaves.push(Leaf {
            key,
            input,
            kind,
            op,
        });
        Some(Predicate::Test {
            field,
            transform,
            op,
            values: start..self.binds.len(),
            guard: field < ALIAS,
        })
    }

    /// Compare a column with a value of the outer query. Django adds no null
    /// test for that value, and accepts it for a foreign key too.
    #[allow(clippy::too_many_arguments)]
    fn correlated(
        &mut self,
        key: String,
        field: usize,
        kind: Kind,
        (lookup, op): (&'static str, Op),
        (rhs, tree): (Arc<Expression>, Py<PyTuple>),
        target: usize,
        nullable: bool,
    ) -> Option<Predicate> {
        let pattern = Pattern::new(op).filter(|_| kind.is_text() && scope::is_bare(&rhs.sql));
        let operator = match pattern {
            Some(_) => "",
            None => op.comparison().filter(|_| kind != Kind::Other)?,
        };
        self.lookups.push((target, lookup));
        if nullable {
            self.lookups.push((target, "isnull"));
        }
        let leaf = self.leaves.len();
        let start = self.binds.len();
        self.binds
            .extend((0..rhs.parameters()).map(|index| (leaf, index)));
        self.leaves.push(Leaf {
            key,
            input: Input::Expression(rhs.clone(), tree),
            kind,
            op,
        });
        Some(Predicate::Comparison(Box::new(Operand {
            field,
            operator,
            pattern,
            rhs: Rhs::Expression(rhs),
            values: start..self.binds.len(),
            guard: true,
        })))
    }

    fn expression(
        &mut self,
        schema: &Schema,
        comparison: Comparison,
        op: Op,
        negated: bool,
    ) -> Option<Predicate> {
        let Comparison {
            field,
            key,
            kind,
            lookup,
            ..
        } = comparison;
        let aliases = self.aliases.get_or_insert_with(Default::default);
        aliases.operands = true;
        let leaf = self.leaves.len();
        let start = self.binds.len();
        let (rhs, input) = match comparison.value {
            Right::Expression(expr, tree) => {
                self.binds
                    .extend((0..expr.parameters()).map(|index| (leaf, index)));
                (Rhs::Expression(expr.clone()), Input::Expression(expr, tree))
            }
            Right::Scalar(_) => return None,
        };
        let operand = Operand {
            field,
            operator: comparison.operator,
            pattern: None,
            rhs,
            values: start..self.binds.len(),
            guard: field < ALIAS,
        };
        if let Some(field) = comparison.target {
            self.lookups.push((field, lookup));
            if negated && field == operand.field && schema.fields[field].nullable {
                self.lookups.push((field, "isnull"));
            }
        } else {
            aliases.lookups.push((kind, lookup));
        }
        if negated && let Some(rhs) = operand.nullable_rhs(schema) {
            self.lookups.push((rhs, "isnull"));
        }
        self.leaves.push(Leaf {
            key,
            input,
            kind,
            op,
        });
        Some(Predicate::Comparison(Box::new(operand)))
    }

    fn child(
        &mut self,
        schema: &Schema,
        annotations: Option<&Annotations>,
        q_cls: &Bound<'_, PyType>,
        node: &Bound<'_, PyAny>,
        negated: bool,
        depth: usize,
    ) -> PyResult<Option<Predicate>> {
        if let Ok(pair) = node.cast_exact::<PyTuple>() {
            if pair.len() != 2 {
                return Ok(None);
            }
            let name = pair.get_borrowed_item(0)?;
            let value = pair.get_borrowed_item(1)?;
            let Some(key) = string(&name) else {
                return Ok(None);
            };
            return Ok(self.test(schema, annotations, key.to_owned(), &value, negated));
        }
        if let Ok(subquery) = node.cast_exact::<Subquery>() {
            let operand = subquery.get();
            let Some(test) = Existence::new(operand, self.binds.len(), schema) else {
                return Ok(None);
            };
            let leaf = self.leaves.len();
            self.binds
                .extend((0..operand.parameters()).map(|i| (leaf, i)));
            self.leaves.push(Leaf {
                // A positional expression has no key.
                key: String::new(),
                input: Input::Subquery(subquery.clone().unbind()),
                kind: Kind::Bool,
                op: Op::True,
            });
            return Ok(Some(Predicate::Subquery(Box::new(test))));
        }
        if let Ok(snapshot) = node.cast_exact::<Snapshot>() {
            let tree = &snapshot.get().tree;
            let empty = Annotations::default();
            let Some((lookup, expr)) =
                annotations
                    .unwrap_or(&empty)
                    .lookup(schema, q_cls, tree.bind(node.py()))
            else {
                return Ok(None);
            };
            let joins = schema.joins.as_ref();
            if joins.is_some_and(|joins| joins.is_many(expr.paths)) {
                return Ok(None);
            }
            let aliases = self.aliases.get_or_insert_with(Default::default);
            aliases.operands = true;
            aliases.needs |= expr.needs;
            aliases.conditions.push(lookup);
            let test = Existence::lookup(expr.clone(), self.binds.len());
            let leaf = self.leaves.len();
            self.binds.extend((0..expr.parameters()).map(|i| (leaf, i)));
            self.leaves.push(Leaf {
                key: String::new(),
                input: Input::Expression(expr, tree.clone_ref(node.py())),
                kind: Kind::Bool,
                op: Op::True,
            });
            return Ok(Some(Predicate::Subquery(Box::new(test))));
        }
        // A user can put a Q in its own children. Bound recursion even for cycles.
        if depth >= 32 || !node.is_exact_instance(q_cls) {
            return Ok(None);
        }
        let py = node.py();
        let (Some(connector), Some(flag), Some(items)) = (
            node.getattr_opt(intern!(py, "connector"))?,
            node.getattr_opt(intern!(py, "negated"))?,
            node.getattr_opt(intern!(py, "children"))?,
        ) else {
            return Ok(None);
        };
        let connector = match string(&connector) {
            Some("AND") => Connector::And,
            Some("OR") => Connector::Or,
            Some("XOR") => Connector::Xor,
            _ => return Ok(None),
        };
        let (Ok(flag), Ok(items)) = (flag.cast_exact::<PyBool>(), items.cast_exact::<PyList>())
        else {
            return Ok(None);
        };
        let flag = flag.is_true();
        let items = list_items(items);
        let mut children = Vec::with_capacity(items.len());
        for item in items {
            let Some(child) =
                self.child(schema, annotations, q_cls, &item, negated ^ flag, depth + 1)?
            else {
                return Ok(None);
            };
            children.push(child);
        }
        Ok(Some(Predicate::Group {
            negated: flag,
            connector,
            children,
        }))
    }
}

pub(super) struct Filter {
    pub(super) predicate: Predicate,
    positional: usize,
    inputs: Inputs,
}

impl Filter {
    pub(super) fn parse(
        schema: &Schema,
        q_cls: &Bound<'_, PyType>,
        args: &Bound<'_, PyTuple>,
        kwargs: &Bound<'_, PyDict>,
        negate: bool,
    ) -> PyResult<Option<Self>> {
        Self::parse_with_annotations(
            schema,
            None,
            q_cls,
            args,
            kwargs,
            negate,
            std::iter::empty(),
        )
    }

    pub(super) fn parse_with_annotations<'a>(
        schema: &Schema,
        select: Option<&Select>,
        q_cls: &Bound<'_, PyType>,
        args: &Bound<'_, PyTuple>,
        kwargs: &Bound<'_, PyDict>,
        negate: bool,
        previous: impl Iterator<Item = JoinStep<'a>> + Clone,
    ) -> PyResult<Option<Self>> {
        let annotations = select.and_then(|select| select.annotations.as_deref());
        Self::read(
            schema,
            select,
            annotations,
            q_cls,
            args,
            kwargs,
            negate,
            previous,
        )
    }

    /// Read the condition of a terminal aggregate. It can name annotations,
    /// but it adds no join or HAVING clause to the queryset.
    pub(super) fn parse_condition(
        schema: &Schema,
        annotations: Option<&Annotations>,
        q_cls: &Bound<'_, PyType>,
        condition: &Bound<'_, PyAny>,
    ) -> PyResult<Option<Self>> {
        Self::read(
            schema,
            None,
            annotations,
            q_cls,
            &PyTuple::new(q_cls.py(), [condition])?,
            &PyDict::new(q_cls.py()),
            false,
            std::iter::empty(),
        )
    }

    #[allow(clippy::too_many_arguments)]
    fn read<'a>(
        schema: &Schema,
        select: Option<&Select>,
        annotations: Option<&Annotations>,
        q_cls: &Bound<'_, PyType>,
        args: &Bound<'_, PyTuple>,
        kwargs: &Bound<'_, PyDict>,
        negate: bool,
        previous: impl Iterator<Item = JoinStep<'a>> + Clone,
    ) -> PyResult<Option<Self>> {
        if !args.is_exact_instance_of::<PyTuple>() || !kwargs.is_exact_instance_of::<PyDict>() {
            return Ok(None);
        }
        let n = args.len() + kwargs.len();
        let mut inputs = Inputs::default();
        let mut children = Vec::with_capacity(n);
        for arg in args.iter_borrowed() {
            let Some(child) = inputs.child(schema, annotations, q_cls, &arg, negate, 0)? else {
                return Ok(None);
            };
            children.push(child);
        }
        // Q keeps positional children first, then sorts keyword pairs by the full key.
        let Some(mut pairs) = with_critical_section(kwargs, || {
            let mut pairs = Vec::with_capacity(kwargs.len());
            for (key, value) in kwargs {
                let key = string(&key)?;
                if matches!(key, "_connector" | "_negated") {
                    return None;
                }
                pairs.push((key.to_owned(), value));
            }
            Some(pairs)
        }) else {
            return Ok(None);
        };
        pairs.sort_unstable_by(|a, b| a.0.cmp(&b.0));
        for (key, value) in pairs {
            let Some(child) = inputs.test(schema, annotations, key, &value, negate) else {
                return Ok(None);
            };
            children.push(child);
        }
        let mut predicate = Predicate::Group {
            negated: negate,
            connector: Connector::And,
            children,
        };
        if let Some(joins) = &schema.joins
            && joins
                .prepare_filter(&mut predicate, select, previous, inputs.check_join_guards)
                .is_none()
        {
            return Ok(None);
        }
        if let (Some(aliases), Some(annotations)) = (&mut inputs.aliases, annotations) {
            aliases.split = having::partition(&predicate, annotations);
            // Django groups by the outer columns of a subquery in HAVING. It
            // also groups by the part of a date, not by its column.
            let having = aliases.split.clause(&predicate, true);
            if Self::contains_subquery(having) || Self::contains_transform(having) {
                return Ok(None);
            }
        }
        Ok(Some(Self {
            predicate,
            positional: args.len(),
            inputs,
        }))
    }

    pub(super) fn is_empty(&self) -> bool {
        self.inputs.leaves.is_empty()
    }

    pub(super) fn subqueries(&self) -> impl Iterator<Item = &Subquery> {
        self.inputs
            .leaves
            .iter()
            .filter_map(|leaf| match &leaf.input {
                Input::Subquery(operand) => Some(operand.get()),
                _ => None,
            })
    }

    pub(super) fn clause(&self, having: bool) -> &Predicate {
        let Some(inputs) = &self.inputs.aliases else {
            return if having {
                &having::OMITTED
            } else {
                &self.predicate
            };
        };
        inputs.split.clause(&self.predicate, having)
    }

    pub(super) fn has_having(&self) -> bool {
        self.inputs
            .aliases
            .as_ref()
            .is_some_and(|a| !matches!(a.split, having::Split::Where))
    }

    pub(super) fn alias_fields(&self) -> u64 {
        self.inputs.aliases.as_ref().map_or(0, |a| a.fields)
    }

    pub(super) fn has_operands(&self) -> bool {
        self.inputs.aliases.as_ref().is_some_and(|a| a.operands)
    }

    pub(super) fn expression_lookups(&self) -> &[(Kind, &'static str)] {
        self.inputs
            .aliases
            .as_ref()
            .map_or(&[], |a| a.lookups.as_slice())
    }

    pub(super) fn conditions(&self) -> &[&'static str] {
        self.inputs
            .aliases
            .as_ref()
            .map_or(&[], |a| a.conditions.as_slice())
    }

    /// The checks that the expressions of this filter need at each read.
    pub(super) fn needs(&self) -> u8 {
        self.inputs.aliases.as_ref().map_or(0, |a| a.needs)
    }

    /// Tell if a lookup starts with this name.
    pub(super) fn mentions(&self, name: &str) -> bool {
        // An expression without a key can contain each name.
        if !self.conditions().is_empty() {
            return true;
        }
        self.inputs.leaves.iter().any(|leaf| {
            leaf.key
                .strip_prefix(name)
                .is_some_and(|rest| rest.is_empty() || rest.starts_with("__"))
        })
    }

    pub(super) fn lookups(&self) -> &[(usize, &'static str)] {
        &self.inputs.lookups
    }

    pub(super) fn bind<'py>(
        &self,
        index: usize,
        integers: &Bound<'py, PyTuple>,
    ) -> PyResult<Bound<'py, PyAny>> {
        if index >= NUMBERS {
            return integers.get_item(1)?.call1((index - NUMBERS,));
        }
        if index == NEVER {
            return Ok(PyBool::new(integers.py(), false).to_owned().into_any());
        }
        let &(leaf, item) = self
            .inputs
            .binds
            .get(index)
            .ok_or_else(|| PyIndexError::new_err("Invalid filter parameter"))?;
        let py = integers.py();
        if item == TRUNCATE_SECOND {
            return Ok(intern!(py, "second").clone().into_any());
        }
        if item == CURRENT_ZONE {
            // The active zone is supplied by the backend at execution time.
            return integers.get_item(3);
        }
        let leaf = &self.inputs.leaves[leaf];
        if let Input::Subquery(operand) = &leaf.input {
            return operand.bind(py).get().bind(item, integers);
        }
        if let Input::Expression(expr, _) = &leaf.input {
            return expr.parameter(item, integers);
        }
        if item >= YEARS {
            let year = leaf.input.values()[0].python(py)?;
            return YearBound::at(item - YEARS).bind(year, integers);
        }
        let value = &leaf.input.values()[item];
        match value {
            Scalar::Text(s) => {
                let (prefix, suffix) = match leaf.op {
                    Op::Contains | Op::IContains => (true, true),
                    Op::StartsWith | Op::IStartsWith => (false, true),
                    Op::EndsWith | Op::IEndsWith => (true, false),
                    _ => return value.python(py),
                };
                let mut pattern = String::with_capacity(s.len() + 2);
                if prefix {
                    pattern.push('%');
                }
                for c in s.chars() {
                    if matches!(c, '%' | '_' | '\\') {
                        pattern.push('\\');
                    }
                    pattern.push(c);
                }
                if suffix {
                    pattern.push('%');
                }
                Ok(PyString::new(py, &pattern).into_any())
            }
            _ => value.bind(leaf.kind, integers),
        }
    }

    pub(super) fn replay<'py>(
        &self,
        q_cls: &Bound<'py, PyType>,
        source: Source,
    ) -> PyResult<(Bound<'py, PyTuple>, Bound<'py, PyDict>)> {
        let Predicate::Group { children, .. } = &self.predicate else {
            unreachable!()
        };
        let mut leaves = self.inputs.leaves.iter();
        let args = replay_args(q_cls, &children[..self.positional], &mut leaves, source)?;
        let kwargs = PyDict::new(q_cls.py());
        for leaf in leaves {
            kwargs.set_item(&leaf.key, leaf.input.replay(q_cls.py(), source)?)?;
        }
        Ok((args, kwargs))
    }
}

impl Filter {
    fn contains_transform(predicate: &Predicate) -> bool {
        match predicate {
            Predicate::Test { transform, .. } => transform.is_some(),
            Predicate::Group { children, .. } => children.iter().any(Self::contains_transform),
            _ => false,
        }
    }
}

/// Tests and leaves have the same depth-first order, including duplicate lookups.
fn replay_args<'py>(
    q_cls: &Bound<'py, PyType>,
    nodes: &[Predicate],
    leaves: &mut std::slice::Iter<'_, Leaf>,
    source: Source,
) -> PyResult<Bound<'py, PyTuple>> {
    let py = q_cls.py();
    let mut args = Vec::with_capacity(nodes.len());
    for node in nodes {
        args.push(match node {
            Predicate::Comparison(_) | Predicate::Test { .. } | Predicate::Exists(_) => {
                let leaf = leaves.next().expect("each test has one input");
                (&leaf.key, leaf.input.replay(py, source)?)
                    .into_pyobject(py)?
                    .into_any()
            }
            Predicate::Subquery(_) => {
                let leaf = leaves.next().expect("each test has one input");
                leaf.input.replay(py, source)?
            }
            Predicate::Group {
                connector,
                negated,
                children,
            } => {
                let kwargs = PyDict::new(py);
                let name = match connector {
                    Connector::And => "AND",
                    Connector::Or => "OR",
                    Connector::Xor => "XOR",
                };
                kwargs.set_item("_connector", name)?;
                kwargs.set_item("_negated", *negated)?;
                q_cls.call(replay_args(q_cls, children, leaves, source)?, Some(&kwargs))?
            }
        });
    }
    PyTuple::new(py, args)
}

#[cfg(test)]
mod tests {
    use super::super::plan::Field;
    use super::*;
    use pyo3::types::PyInt;

    fn schema() -> Schema {
        let fields = [
            ("id", Kind::Auto),
            ("name", Kind::Text),
            ("size", Kind::Int4),
            ("active", Kind::Bool),
            ("ratio", Kind::Float),
            ("rank", Kind::Positive2),
        ]
        .into_iter()
        .map(|(name, kind)| Field {
            name: name.into(),
            attname: name.into(),
            column: name.into(),
            kind,
            nullable: name == "name",
        })
        .collect();
        Schema::new("test".into(), fields, 0, vec![], (6, 1)).unwrap()
    }

    #[test]
    fn binds_in_django_order_but_keeps_original_inputs_for_replay() -> PyResult<()> {
        Python::initialize();
        Python::attach(|py| {
            let q = py.get_type::<PyAny>();
            let ids = PyList::new(py, [4, 4, 2])?;
            let kwargs = PyDict::new(py);
            kwargs.set_item("size__range", (1, 3))?;
            kwargs.set_item("pk__in", &ids)?;
            kwargs.set_item("name__contains", r"_\%")?;
            kwargs.set_item("active", false)?;
            let filter =
                Filter::parse(&schema(), &q, &PyTuple::empty(py), &kwargs, false)?.unwrap();
            ids.append(7)?;
            kwargs.clear();
            let types = py.eval(c"(int, type('Int4', (int,), {}), int)", None, None)?;
            let types = types.cast::<PyTuple>()?;
            let params = (0..5)
                .map(|i| filter.bind(i, types))
                .collect::<PyResult<Vec<_>>>()?;
            assert_eq!(params[0].extract::<String>()?, r"%\_\\\%%");
            assert!(params[1].is_exact_instance_of::<PyInt>());
            assert!(params[3].is_exact_instance(&types.get_item(1)?));
            assert_eq!(
                params[1..]
                    .iter()
                    .map(|p| p.extract::<i64>())
                    .collect::<PyResult<Vec<_>>>()?,
                [4, 2, 1, 3]
            );
            let (args, replay) = filter.replay(&q, Source::Django)?;
            assert!(args.is_empty());
            let expected = py.eval(
                cr#"{
                    'pk__in': [4, 4, 2],
                    'name__contains': r'_\%',
                    'size__range': (1, 3),
                    'active': False,
                }"#,
                None,
                None,
            )?;
            assert!(replay.eq(expected)?);
            Ok(())
        })
    }

    #[test]
    fn nested_negation_changes_the_null_guard() -> PyResult<()> {
        Python::initialize();
        Python::attach(|py| {
            let q = py
                .import("types")?
                .getattr("SimpleNamespace")?
                .cast_into::<PyType>()?;
            let node = q.call0()?;
            node.setattr("connector", "OR")?;
            node.setattr("negated", true)?;
            node.setattr(
                "children",
                py.eval(c"[('name__in', ['a', None]), ('active', True)]", None, None)?,
            )?;
            let args = PyTuple::new(py, [&node])?;
            let kwargs = PyDict::new(py);
            let single = Filter::parse(&schema(), &q, &args, &kwargs, false)?.unwrap();
            assert!(single.lookups().contains(&(1, "isnull")));
            let filter = Filter::parse(&schema(), &q, &args, &kwargs, true)?.unwrap();
            assert!(!filter.lookups().contains(&(1, "isnull")));
            let Predicate::Group {
                children,
                negated: true,
                ..
            } = filter.predicate
            else {
                panic!()
            };
            assert!(matches!(
                children[0],
                Predicate::Group {
                    connector: Connector::Or,
                    negated: true,
                    ..
                }
            ));
            node.setattr("children", PyList::new(py, [("name", "a")])?)?;
            let filter = Filter::parse(&schema(), &q, &args, &kwargs, false)?.unwrap();
            assert!(filter.lookups().contains(&(1, "isnull")));
            node.setattr("children", PyList::new(py, [&node])?)?;
            assert!(Filter::parse(&schema(), &q, &args, &kwargs, false)?.is_none());
            Ok(())
        })
    }

    #[test]
    fn unsupported_values_stay_with_django_and_keep_their_state() -> PyResult<()> {
        Python::initialize();
        Python::attach(|py| {
            let q = py.get_type::<PyAny>();
            let args = PyTuple::empty(py);
            let parse =
                |kwargs: &Bound<'_, PyDict>| Filter::parse(&schema(), &q, &args, kwargs, false);
            let it = py.eval(c"iter([1, 2])", None, None)?;
            let kwargs = PyDict::new(py);
            kwargs.set_item("size__in", &it)?;
            assert!(parse(&kwargs)?.is_none());
            assert_eq!(it.call_method0("__next__")?.extract::<i64>()?, 1);
            let cases = py.eval(
                c"[
                    {'name__isnull': 0}, {'size': 1 << 31}, {'rank': -1}, {'pk': True},
                    {'name__in': [1]}, {'ratio': float('nan')}, {'size': type('N', (int,), {})(1)},
                    {'id__range': (1,)}, {'name__unknown': 'x'}, {'name': chr(0)},
                ]",
                None,
                None,
            )?;
            for case in cases.try_iter()? {
                assert!(parse(case?.cast::<PyDict>()?)?.is_none());
            }
            kwargs.clear();
            kwargs.set_item("name", py.None())?;
            let filter = parse(&kwargs)?.unwrap();
            assert!(filter.lookups().contains(&(1, "exact")));
            assert!(filter.lookups().contains(&(1, "isnull")));
            let Predicate::Group { children, .. } = filter.predicate else {
                panic!()
            };
            assert!(matches!(
                children[0],
                Predicate::Test { op: Op::IsNull, .. }
            ));
            Ok(())
        })
    }

    #[test]
    fn in_treats_signed_zeros_as_equal_without_changing_the_first_sign() -> PyResult<()> {
        Python::initialize();
        Python::attach(|py| {
            let q = py.get_type::<PyAny>();
            let kwargs = PyDict::new(py);
            kwargs.set_item("ratio__in", (-0.0, 0.0, 1.5, 1.5))?;
            let empty = PyTuple::empty(py);
            let filter = Filter::parse(&schema(), &q, &empty, &kwargs, false)?.unwrap();
            assert!(filter.bind(0, &empty)?.extract::<f64>()?.is_sign_negative());
            assert_eq!(filter.bind(1, &empty)?.extract::<f64>()?, 1.5);
            assert!(filter.bind(2, &empty).is_err());
            Ok(())
        })
    }

    #[cfg(Py_GIL_DISABLED)]
    #[test]
    fn a_concurrent_list_update_cannot_change_pending_items() -> PyResult<()> {
        Python::initialize();
        Python::attach(|py| {
            let list = PyList::new(py, [1, 2])?;
            let mut items = list_items(&list);
            assert_eq!(items.next().unwrap().extract::<i64>()?, 1);
            list.set_item(1, 3)?;
            assert_eq!(items.next().unwrap().extract::<i64>()?, 2);
            Ok(())
        })
    }
}
