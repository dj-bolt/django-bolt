//! Read Django filters without resolving expressions or consuming iterators.

use super::plan::{Kind, Op, Predicate, Schema};
use super::value::{Scalar, string};
use ahash::AHashSet;
use pyo3::exceptions::PyIndexError;
use pyo3::intern;
use pyo3::prelude::*;
use pyo3::sync::critical_section::with_critical_section;
use pyo3::types::{PyBool, PyDict, PyList, PyRange, PySet, PyString, PyTuple, PyType};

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

enum Input {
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
            Self::One(v) => std::slice::from_ref(v),
            Self::List(v) | Self::Tuple(v) => v,
        }
    }

    fn replay<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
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

/// A bind points to one original scalar. IN can omit nulls and duplicates.
/// Keep all the inputs so replay needs no reference to a mutable Python object.
#[derive(Default)]
struct Inputs {
    leaves: Vec<Leaf>,
    binds: Vec<(usize, usize)>,
    lookups: Vec<(usize, &'static str)>,
}

impl Inputs {
    fn test(
        &mut self,
        schema: &Schema,
        key: String,
        value: &Bound<'_, PyAny>,
        negated: bool,
    ) -> Option<Predicate> {
        let (field, suffix, owner) = if let Some(joins) = &schema.joins {
            if let Some(field) = schema.find(&key) {
                // A related field can have the same name as a lookup.
                (field, "exact", joins.lookup(&key))
            } else {
                let (name, suffix) = key.rsplit_once("__")?;
                (schema.find(name)?, suffix, joins.lookup(name))
            }
        } else {
            let (name, suffix) = key.split_once("__").unwrap_or((&key, "exact"));
            (schema.find(name)?, suffix, None)
        };
        let attr = &schema.fields[field];
        let kind = attr.kind;
        let relation = owner.is_some() || attr.name != attr.attname;
        let lookup_field = owner.unwrap_or(field);
        let &(lookup, mut op) = LOOKUPS.iter().find(|(name, _)| *name == suffix)?;
        let input = Input::read(kind, op, value)?;
        let leaf = self.leaves.len();
        let start = self.binds.len();
        self.lookups.push((lookup_field, lookup));
        match (&input, op) {
            (Input::One(Scalar::Null), Op::Eq | Op::IExact) if !relation || op == Op::Eq => {
                self.lookups.push((lookup_field, "isnull"));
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
                let decimals = if kind == Kind::Decimal {
                    Some(PySet::empty(value.py()).ok()?)
                } else {
                    seen.reserve(input.values().len());
                    None
                };
                self.binds.reserve(input.values().len());
                for (i, item) in input.values().iter().enumerate() {
                    if *item == Scalar::Null {
                        // Django 6.1 excludes NULLs when the caller listed None.
                        if negated && attr.nullable && schema.features.exclude_null_in {
                            op = Op::InOrNull;
                        }
                        continue;
                    }
                    // Match Decimal equality without rounding or losing the first scale.
                    if let Scalar::Decimal(amount) = item {
                        let set = decimals.as_ref()?;
                        let previous = set.len();
                        set.add(amount.bound.bind(value.py())).ok()?;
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
            (_, _) if kind == Kind::Text && !relation => self.binds.push((leaf, 0)),
            _ => return None,
        }
        if negated && attr.nullable && !matches!(op, Op::IsNull | Op::IsNotNull) {
            self.lookups.push((lookup_field, "isnull"));
        }
        self.leaves.push(Leaf {
            key,
            input,
            kind,
            op,
        });
        Some(Predicate::Test {
            field,
            op,
            values: start..self.binds.len(),
            guard: true,
        })
    }

    fn child(
        &mut self,
        schema: &Schema,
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
            return Ok(self.test(schema, key.to_owned(), &value, negated));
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
        let or = match string(&connector) {
            Some("AND") => false,
            Some("OR") => true,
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
            let Some(child) = self.child(schema, q_cls, &item, negated ^ flag, depth + 1)? else {
                return Ok(None);
            };
            children.push(child);
        }
        Ok(Some(Predicate::Group {
            negated: flag,
            or,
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
        if !args.is_exact_instance_of::<PyTuple>() || !kwargs.is_exact_instance_of::<PyDict>() {
            return Ok(None);
        }
        let n = args.len() + kwargs.len();
        let mut inputs = Inputs::default();
        let mut children = Vec::with_capacity(n);
        for arg in args.iter_borrowed() {
            let Some(child) = inputs.child(schema, q_cls, &arg, negate, 0)? else {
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
            let Some(child) = inputs.test(schema, key, &value, negate) else {
                return Ok(None);
            };
            children.push(child);
        }
        let mut predicate = Predicate::Group {
            negated: negate,
            or: false,
            children,
        };
        if let Some(joins) = &schema.joins {
            joins.prepare_guards(&mut predicate);
        }
        Ok(Some(Self {
            predicate,
            positional: args.len(),
            inputs,
        }))
    }

    pub(super) fn lookups(&self) -> &[(usize, &'static str)] {
        &self.inputs.lookups
    }

    pub(super) fn bind<'py>(
        &self,
        index: usize,
        integers: &Bound<'py, PyTuple>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let &(leaf, item) = self
            .inputs
            .binds
            .get(index)
            .ok_or_else(|| PyIndexError::new_err("Invalid filter parameter"))?;
        let leaf = &self.inputs.leaves[leaf];
        let value = &leaf.input.values()[item];
        let py = integers.py();
        match value {
            Scalar::Int(n) => {
                let width = match leaf.kind {
                    Kind::Int2 | Kind::Positive2 => 0,
                    Kind::Int4 | Kind::Positive4 => 1,
                    Kind::Int8 | Kind::Positive8 => 2,
                    _ => return value.python(py),
                };
                integers.get_borrowed_item(width)?.call1((*n,))
            }
            Scalar::Decimal(amount) => Ok(amount.bound.clone_ref(py).into_bound(py)),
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
            _ => value.python(py),
        }
    }

    pub(super) fn replay<'py>(
        &self,
        q_cls: &Bound<'py, PyType>,
    ) -> PyResult<(Bound<'py, PyTuple>, Bound<'py, PyDict>)> {
        let Predicate::Group { children, .. } = &self.predicate else {
            unreachable!()
        };
        let mut leaves = self.inputs.leaves.iter();
        let args = replay_args(q_cls, &children[..self.positional], &mut leaves)?;
        let kwargs = PyDict::new(q_cls.py());
        for leaf in leaves {
            kwargs.set_item(&leaf.key, leaf.input.replay(q_cls.py())?)?;
        }
        Ok((args, kwargs))
    }
}

/// Tests and leaves have the same depth-first order, including duplicate lookups.
fn replay_args<'py>(
    q_cls: &Bound<'py, PyType>,
    nodes: &[Predicate],
    leaves: &mut std::slice::Iter<'_, Leaf>,
) -> PyResult<Bound<'py, PyTuple>> {
    let py = q_cls.py();
    let mut args = Vec::with_capacity(nodes.len());
    for node in nodes {
        args.push(match node {
            Predicate::Test { .. } => {
                let leaf = leaves.next().expect("each test has one input");
                (&leaf.key, leaf.input.replay(py)?)
                    .into_pyobject(py)?
                    .into_any()
            }
            Predicate::Group {
                or,
                negated,
                children,
            } => {
                let kwargs = PyDict::new(py);
                kwargs.set_item("_connector", if *or { "OR" } else { "AND" })?;
                kwargs.set_item("_negated", *negated)?;
                q_cls.call(replay_args(q_cls, children, leaves)?, Some(&kwargs))?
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
            let (args, replay) = filter.replay(&q)?;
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
                    or: true,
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
