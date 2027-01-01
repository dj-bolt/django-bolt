//! Reuse the plan of a prebuilt query while its complete state stays the same.
//!
//! An application can edit a Query in place, and `Query.clone()` copies only
//! its containers. Thus a plan is valid only for the state that produced it.
//! A snapshot holds each value that one can reach from the Query. The next read
//! compares the live objects with the snapshot in a single pass. That pass runs
//! no Python code. All other state is checked by the guards that the first
//! inspection used, which this module records, and by the caller.
//!
//! An unknown class anywhere in the query prevents a snapshot.

use super::Checks;
use ahash::{AHashMap, AHashSet, RandomState};
use pyo3::exceptions::PyValueError;
use pyo3::intern;
use pyo3::prelude::*;
use pyo3::sync::critical_section::with_critical_section;
use pyo3::types::{
    PyDict, PyFrozenSet, PyInt, PyList, PySet, PyString, PyTuple, PyType, PyWeakrefReference,
};
use std::cell::{Cell, RefCell};
use std::sync::atomic::{AtomicBool, AtomicU8, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex, MutexGuard, PoisonError};

/// The number of prebuilt queries for each operation, and of the queries derived from each one.
const QUERIES: usize = 1024;
const VARIANTS: usize = 4;
/// A full table looks for unused queries after this number of refused reads.
const PATIENCE: usize = 4 * QUERIES;
/// The number of values in one snapshot. A longer list of keys has no reuse.
const VALUES: usize = 1024;
const DEPTH: usize = 24;
/// The number of queries that were read once. Each pair of places can hold the same queries.
const SEEN: usize = 512;

#[derive(Clone, Copy, PartialEq)]
enum Rule {
    /// An immutable value.
    Scalar,
    /// `Query.clone()` can make another object with the same state.
    Container,
    /// All clones share this object.
    Node,
    /// A node whose original arguments have no effect on a read.
    Opaque,
    /// A field. The caller checks the model, the relations and the columns.
    Field,
    Function,
}

enum Shape {
    Value(Py<PyAny>),
    /// The content of this object is checked elsewhere, or has no effect.
    Pointer(usize),
    /// A function and its code.
    Function(usize, Py<PyAny>),
    /// The address, the class, and the attributes in order. A container has the address zero.
    Object(usize, usize, Vec<(Py<PyAny>, Shape)>),
    Dict(Vec<(Py<PyAny>, Shape)>),
    List(Vec<Shape>),
    Tuple(Vec<Shape>),
    Set(Vec<Py<PyAny>>),
    FrozenSet(Vec<Py<PyAny>>),
}

fn attributes<'py>(value: &Bound<'py, PyAny>) -> Option<Bound<'py, PyDict>> {
    let py = value.py();
    // An application can replace __getattribute__ or __dict__ on the class.
    // SAFETY: the function takes a borrowed object and returns a new reference, or null with an error.
    unsafe {
        let dict = pyo3::ffi::PyObject_GenericGetDict(value.as_ptr(), std::ptr::null_mut());
        Bound::from_owned_ptr_or_err(py, dict)
    }
    .ok()?
    .cast_into_exact()
    .ok()
}

/// Compare two exact strings or integers. No other class has a comparison without Python code.
fn equal(expected: &Py<PyAny>, value: &Bound<'_, PyAny>) -> bool {
    if expected.is(value) {
        return true;
    }
    let expected = expected.bind(value.py());
    ((expected.is_exact_instance_of::<PyString>() && value.is_exact_instance_of::<PyString>())
        || (expected.is_exact_instance_of::<PyInt>() && value.is_exact_instance_of::<PyInt>()))
        && expected.eq(value).unwrap_or(false)
}

fn members(expected: &[Py<PyAny>], items: impl Iterator<Item = Py<PyAny>>) -> bool {
    // The iteration order of a copied set can differ. These sets are small.
    let mut count = 0;
    for item in items {
        if !expected.iter().any(|e| e.is(&item)) {
            return false;
        }
        count += 1;
    }
    count == expected.len()
}

type Work<'a, 'py> = Vec<(&'a Shape, Bound<'py, PyAny>)>;

impl Shape {
    /// Compare one value. Add its parts to `work`, because a critical section must not contain another one.
    fn check<'a, 'py>(&'a self, value: Bound<'py, PyAny>, work: &mut Work<'a, 'py>) -> bool {
        match self {
            Self::Value(expected) => equal(expected, &value),
            Self::Pointer(at) => value.as_ptr() as usize == *at,
            _ => {
                work.push((self, value));
                true
            }
        }
    }

    fn check_entries<'a, 'py>(
        entries: &'a [(Py<PyAny>, Shape)],
        dict: &Bound<'py, PyDict>,
        work: &mut Work<'a, 'py>,
    ) -> bool {
        with_critical_section(dict, || {
            dict.len() == entries.len()
                && dict
                    .iter()
                    .zip(entries)
                    .all(|((key, value), (name, shape))| {
                        equal(name, &key) && shape.check(value, work)
                    })
        })
    }

    fn check_parts<'a, 'py>(&'a self, value: &Bound<'py, PyAny>, work: &mut Work<'a, 'py>) -> bool {
        let py = value.py();
        match self {
            Self::Value(_) | Self::Pointer(_) => unreachable!("compared by check()"),
            Self::Function(at, code) => {
                value.as_ptr() as usize == *at
                    && value
                        .getattr(intern!(py, "__code__"))
                        .is_ok_and(|live| code.is(&live))
            }
            Self::Object(at, class, entries) => {
                value.get_type_ptr() as usize == *class
                    && (*at == 0 || value.as_ptr() as usize == *at)
                    && attributes(value)
                        .is_some_and(|dict| Self::check_entries(entries, &dict, work))
            }
            Self::Dict(entries) => value
                .cast_exact::<PyDict>()
                .is_ok_and(|dict| Self::check_entries(entries, dict, work)),
            Self::List(shapes) => value.cast_exact::<PyList>().is_ok_and(|items| {
                with_critical_section(items, || {
                    items.len() == shapes.len()
                        && items
                            .iter()
                            .zip(shapes)
                            .all(|(item, shape)| shape.check(item, work))
                })
            }),
            Self::Tuple(shapes) => value.cast_exact::<PyTuple>().is_ok_and(|items| {
                items.len() == shapes.len()
                    && items
                        .iter()
                        .zip(shapes)
                        .all(|(item, shape)| shape.check(item, work))
            }),
            Self::Set(expected) => value.cast_exact::<PySet>().is_ok_and(|items| {
                with_critical_section(items, || {
                    items.len() == expected.len()
                        && (expected.is_empty()
                            || members(expected, items.iter().map(Bound::unbind)))
                })
            }),
            Self::FrozenSet(expected) => value.cast_exact::<PyFrozenSet>().is_ok_and(|items| {
                items.len() == expected.len()
                    && (expected.is_empty() || members(expected, items.iter().map(Bound::unbind)))
            }),
        }
    }

    fn matches<'py>(&self, value: &Bound<'py, PyAny>) -> bool {
        let mut work = Vec::with_capacity(32);
        if !self.check(value.clone(), &mut work) {
            return false;
        }
        while let Some((shape, value)) = work.pop() {
            if !shape.check_parts(&value, &mut work) {
                return false;
            }
        }
        true
    }
}

/// Take a snapshot. None means that a later read cannot compare the state.
struct Recorder<'a> {
    rules: &'a AHashMap<usize, (Py<PyType>, Rule)>,
    visited: AHashSet<usize>,
    left: usize,
}

type Items<'py> = Vec<(Bound<'py, PyAny>, Bound<'py, PyAny>)>;

fn items<'py>(dict: &Bound<'py, PyDict>) -> Items<'py> {
    with_critical_section(dict, || dict.iter().collect())
}

impl Recorder<'_> {
    fn all<'py>(
        &mut self,
        values: impl Iterator<Item = Bound<'py, PyAny>>,
        depth: usize,
    ) -> Option<Vec<Shape>> {
        values.map(|item| self.value(&item, depth + 1)).collect()
    }

    fn scalars<'py>(
        &mut self,
        values: impl Iterator<Item = Bound<'py, PyAny>>,
    ) -> Option<Vec<Py<PyAny>>> {
        values
            .map(|item| {
                self.left = self.left.checked_sub(1)?;
                self.scalar(&item).then(|| item.unbind())
            })
            .collect()
    }

    fn scalar(&self, value: &Bound<'_, PyAny>) -> bool {
        // PyType_Check() reads a flag. It does not call a metaclass.
        value.is_instance_of::<PyType>()
            || self
                .rules
                .get(&(value.get_type_ptr() as usize))
                .is_some_and(|(_, rule)| *rule == Rule::Scalar)
    }

    fn entries<'py>(
        &mut self,
        items: Items<'py>,
        mut shape: impl FnMut(&mut Self, &str, &Bound<'py, PyAny>) -> Option<Shape>,
    ) -> Option<Vec<(Py<PyAny>, Shape)>> {
        items
            .into_iter()
            .map(|(key, value)| {
                let name = key.cast_exact::<PyString>().ok()?;
                let shape = shape(self, name.to_str().ok()?, &value)?;
                Some((key.unbind(), shape))
            })
            .collect()
    }

    fn value(&mut self, value: &Bound<'_, PyAny>, depth: usize) -> Option<Shape> {
        self.left = self.left.checked_sub(1)?;
        if depth > DEPTH {
            return None;
        }
        if self.scalar(value) {
            return Some(Shape::Value(value.clone().unbind()));
        }
        let class = value.get_type_ptr() as usize;
        let at = value.as_ptr() as usize;
        if let Some((_, rule)) = self.rules.get(&class) {
            let rule = *rule;
            if rule == Rule::Function {
                let code = value.getattr(intern!(value.py(), "__code__")).ok()?;
                return Some(Shape::Function(at, code.unbind()));
            }
            let shared = rule != Rule::Container;
            // The snapshot already has the attributes of a shared object.
            if shared && !self.visited.insert(at) {
                return Some(Shape::Pointer(at));
            }
            let items = items(&attributes(value)?);
            let entries = self.entries(items, |recorder, name, item| match rule {
                Rule::Opaque if name == "_constructor_args" => {
                    Some(Shape::Pointer(item.as_ptr() as usize))
                }
                Rule::Field if name != "instance_lookups" => recorder.attribute(item),
                _ => recorder.value(item, depth + 1),
            })?;
            return Some(Shape::Object(if shared { at } else { 0 }, class, entries));
        }
        if let Ok(dict) = value.cast_exact::<PyDict>() {
            let items = items(dict);
            return self
                .entries(items, |recorder, _, item| recorder.value(item, depth + 1))
                .map(Shape::Dict);
        }
        if let Ok(list) = value.cast_exact::<PyList>() {
            return self.all(list.to_tuple().iter(), depth).map(Shape::List);
        }
        if let Ok(tuple) = value.cast_exact::<PyTuple>() {
            return self.all(tuple.iter(), depth).map(Shape::Tuple);
        }
        if let Ok(set) = value.cast_exact::<PySet>() {
            let items: Vec<_> = with_critical_section(set, || set.iter().collect());
            return self.scalars(items.into_iter()).map(Shape::Set);
        }
        if let Ok(set) = value.cast_exact::<PyFrozenSet>() {
            return self.scalars(set.iter()).map(Shape::FrozenSet);
        }
        None
    }

    /// A field refers to its model, and thus to all of its relations. Do not follow them.
    fn attribute(&mut self, value: &Bound<'_, PyAny>) -> Option<Shape> {
        self.left = self.left.checked_sub(1)?;
        Some(if self.scalar(value) {
            Shape::Value(value.clone().unbind())
        } else {
            Shape::Pointer(value.as_ptr() as usize)
        })
    }
}

/// The guards that one inspection used. A failed guard prevents the reuse.
#[derive(Default)]
struct Trace {
    guards: Vec<Arc<Checks>>,
    failed: bool,
}

thread_local! {
    static TRACING: Cell<bool> = const { Cell::new(false) };
    static TRACE: RefCell<Trace> = RefCell::default();
}

/// Record a guard for the inspection on this thread.
pub(super) fn trace(checks: &Arc<Checks>, unchanged: bool) {
    if TRACING.get() {
        TRACE.with_borrow_mut(|trace| {
            trace.failed |= !unchanged;
            if !trace.guards.iter().any(|known| Arc::ptr_eq(known, checks)) {
                trace.guards.push(checks.clone());
            }
        });
    }
}

struct Tracing;

impl Tracing {
    fn start() -> Self {
        drop(TRACE.take());
        TRACING.set(true);
        Self
    }

    fn finish(self) -> Trace {
        TRACE.take()
    }
}

impl Drop for Tracing {
    fn drop(&mut self) {
        TRACING.set(false);
    }
}

struct Variant {
    query: Shape,
    parts: Shape,
    guards: Vec<Arc<Checks>>,
    value: Py<PyAny>,
}

/// The operation, and the newest objects of a query that all of its clones share.
type Key = (u64, usize, usize);

struct Prebuilt {
    /// Each callback removes this entry when its object is deleted.
    _anchors: Vec<Py<PyWeakrefReference>>,
    variants: Mutex<Vec<Arc<Variant>>>,
    /// An application can build a new variant for each request. Stop the snapshots that no read uses.
    credits: AtomicU8,
    used: AtomicBool,
}

const CREDITS: u8 = 8;

type Seen = (Key, Vec<Py<PyWeakrefReference>>);

#[derive(Default)]
struct Table {
    queries: AHashMap<Key, Arc<Prebuilt>>,
    seen: Vec<Option<Seen>>,
    /// The number of reads that found no place in `queries`.
    refused: usize,
}

fn locked<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    // No holder runs Python code or deletes a Python object. Deletion can call Release on the same thread.
    mutex.lock().unwrap_or_else(PoisonError::into_inner)
}

#[pyclass(frozen, module = "django_bolt._core")]
struct Release {
    key: Key,
    table: Arc<Mutex<Table>>,
}

#[pymethods]
impl Release {
    fn __call__(&self, _reference: &Bound<'_, PyAny>) {
        let entry = locked(&self.table).queries.remove(&self.key);
        drop(entry);
    }
}

#[pyclass(frozen, name = "_OrmReuse", module = "django_bolt._core")]
pub(super) struct Reuse {
    rules: AHashMap<usize, (Py<PyType>, Rule)>,
    where_node: Py<PyType>,
    column: Py<PyType>,
    table: Arc<Mutex<Table>>,
    hasher: RandomState,
    turn: AtomicUsize,
}

#[pymethods]
impl Reuse {
    #[new]
    fn new(
        rules: Vec<(Py<PyType>, String)>,
        where_node: Py<PyType>,
        column: Py<PyType>,
    ) -> PyResult<Self> {
        let rules = rules
            .into_iter()
            .map(|(class, name)| {
                let rule = match name.as_str() {
                    "scalar" => Rule::Scalar,
                    "container" => Rule::Container,
                    "node" => Rule::Node,
                    "opaque" => Rule::Opaque,
                    "field" => Rule::Field,
                    "function" => Rule::Function,
                    _ => return Err(PyValueError::new_err(name)),
                };
                Ok((class.as_ptr() as usize, (class, rule)))
            })
            .collect::<PyResult<_>>()?;
        Ok(Self {
            rules,
            where_node,
            column,
            table: Arc::default(),
            hasher: RandomState::new(),
            turn: AtomicUsize::new(0),
        })
    }

    fn __len__(&self) -> usize {
        locked(&self.table).queries.len()
    }

    fn clear(&self) {
        let table = std::mem::take(&mut *locked(&self.table));
        drop(table);
    }

    /// Tell if this query was read before. Its next reads can then reuse the result of `read()`.
    fn repeated(&self, query: &Bound<'_, PyAny>, terminal: &str) -> PyResult<bool> {
        Ok(self.entry(query, terminal)?.is_some_and(|entry| {
            entry.credits.load(Ordering::Relaxed) != 0 || !locked(&entry.variants).is_empty()
        }))
    }

    /// Return `build(subject, terminal, repeated)`, or an earlier result for the same state.
    /// `repeated` tells that the next read can reuse this result.
    /// `live(result, subject)` checks the state that does not belong to the query.
    fn read<'py>(
        &self,
        query: &Bound<'py, PyAny>,
        parts: &Bound<'py, PyTuple>,
        terminal: &str,
        build: &Bound<'py, PyAny>,
        live: &Bound<'py, PyAny>,
        subject: &Bound<'py, PyAny>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let py = query.py();
        let Some(entry) = self.entry(query, terminal)? else {
            return build.call1((subject, terminal, false));
        };
        let full = || build.call1((subject, terminal, false));
        let variants = locked(&entry.variants).clone();
        for (index, variant) in variants.iter().enumerate() {
            if !variant.query.matches(query) || !variant.parts.matches(parts) {
                continue;
            }
            for guard in &variant.guards {
                if !guard.unchanged(py)? {
                    return full();
                }
            }
            let value = variant.value.bind(py);
            if !live.call1((value, subject))?.is_truthy()? {
                // A setting or a model changed. Make a new plan, which can then be reused.
                locked(&entry.variants).retain(|v| !Arc::ptr_eq(v, variant));
                break;
            }
            if index != 0 {
                let mut order = locked(&entry.variants);
                if let Some(at) = order.iter().position(|v| Arc::ptr_eq(v, variant)) {
                    order[..=at].rotate_right(1);
                }
            }
            if entry.credits.load(Ordering::Relaxed) < CREDITS {
                entry.credits.store(CREDITS, Ordering::Relaxed);
            }
            entry.used.store(true, Ordering::Relaxed);
            return Ok(value.clone());
        }
        let credits = entry.credits.load(Ordering::Relaxed);
        if credits == 0 {
            return full();
        }
        entry.credits.store(credits - 1, Ordering::Relaxed);
        let mut recorder = Recorder {
            rules: &self.rules,
            visited: AHashSet::new(),
            left: VALUES,
        };
        let Some(shape) = recorder.value(query, 0) else {
            return full();
        };
        let Some(parts_shape) = recorder.value(parts, 0) else {
            return full();
        };
        let tracing = Tracing::start();
        let value = build.call1((subject, terminal, true))?;
        let trace = tracing.finish();
        // An edit by another thread, or a value that Django cached, can change the state meanwhile.
        if value.is_none() || trace.failed || !shape.matches(query) || !parts_shape.matches(parts) {
            return Ok(value);
        }
        let variant = Arc::new(Variant {
            query: shape,
            parts: parts_shape,
            guards: trace.guards,
            value: value.clone().unbind(),
        });
        let mut order = locked(&entry.variants);
        order.insert(0, variant);
        let last = if order.len() > VARIANTS {
            order.pop()
        } else {
            None
        };
        drop(order);
        drop(last);
        Ok(value)
    }
}

impl Reuse {
    /// Find the last leaf of WHERE and the last annotation. A query derived for
    /// one request has a new object there, even if its parent is prebuilt.
    fn anchors<'py>(
        &self,
        query: &Bound<'py, PyAny>,
        terminal: &str,
    ) -> Option<(Key, Vec<Bound<'py, PyAny>>)> {
        let py = query.py();
        let data = attributes(query)?;
        // The state of a set operation keeps the plans of its operands. Inspect each one again.
        let combinator = data.get_item(intern!(py, "combinator")).ok()?;
        if combinator.is_some_and(|name| !name.is_none()) {
            return None;
        }
        let operation = terminal.bytes().fold(0, |hash: u64, byte| {
            (hash << 5) ^ (hash >> 59) ^ u64::from(byte)
        });
        let mut key = (operation, 0, 0);
        let mut anchors = Vec::with_capacity(2);
        let mut node = data.get_item(intern!(py, "where")).ok()??;
        for _ in 0..DEPTH {
            if !node.is_exact_instance(self.where_node.bind(py)) {
                key.1 = node.as_ptr() as usize;
                anchors.push(node);
                break;
            }
            let children = attributes(&node)?
                .get_item(intern!(py, "children"))
                .ok()??
                .cast_into_exact::<PyList>()
                .ok()?;
            match children.len().checked_sub(1) {
                Some(last) => node = children.get_item(last).ok()?,
                None => break,
            }
        }
        let last = |name| {
            let mapping = data
                .get_item(name)
                .ok()??
                .cast_into_exact::<PyDict>()
                .ok()?;
            with_critical_section(&mapping, || mapping.iter().last().map(|(_, value)| value))
        };
        // Django shares the column of a field between all queries.
        if let Some(expr) = last(intern!(py, "annotations"))
            && !expr.is_exact_instance(self.column.bind(py))
        {
            key.2 = expr.as_ptr() as usize;
            anchors.push(expr);
        }
        if anchors.is_empty() {
            let table = last(intern!(py, "alias_map"))?;
            key.1 = table.as_ptr() as usize;
            anchors.push(table);
        }
        anchors
            .iter()
            .all(|item| {
                self.rules
                    .get(&(item.get_type_ptr() as usize))
                    .is_some_and(|(_, rule)| {
                        matches!(rule, Rule::Container | Rule::Node | Rule::Opaque)
                    })
            })
            .then_some((key, anchors))
    }

    /// Record the first read of a query. Tell if there was one before.
    fn see(&self, py: Python<'_>, key: Key, references: Vec<Py<PyWeakrefReference>>) -> bool {
        let slot = (self.hasher.hash_one(key) as usize) % (SEEN / 2) * 2;
        let mut table = locked(&self.table);
        if table.seen.is_empty() {
            table.seen.resize_with(SEEN, || None);
        }
        let mut pair = [table.seen[slot].take(), table.seen[slot + 1].take()];
        drop(table);
        // A new object can have the address of a deleted one, but not its weak reference.
        let known = pair.iter().position(|seen| {
            seen.as_ref().is_some_and(|(known, others)| {
                *known == key && others.iter().zip(&references).all(|(a, b)| a.is(b))
            })
        });
        match known {
            Some(place) => pair[place] = None,
            None => {
                // A query of one request is already deleted. Replace it first.
                // If both queries are live, replace neither of them half of the time.
                // More than two can share the pair, and each needs a second read to leave it.
                let live = |(_, others): &Seen| {
                    others
                        .iter()
                        .all(|reference| reference.bind(py).upgrade().is_some())
                };
                let free = pair
                    .iter()
                    .position(|seen| !seen.as_ref().is_some_and(live));
                let turn = self.turn.fetch_add(1, Ordering::Relaxed);
                let place = free.unwrap_or((self.hasher.hash_one(turn) & 3) as usize);
                if let Some(place) = pair.get_mut(place) {
                    *place = Some((key, references));
                }
            }
        }
        let mut table = locked(&self.table);
        if let Some(places) = table.seen.get_mut(slot..slot + 2) {
            pair.swap_with_slice(places);
        }
        drop(table);
        known.is_some()
    }

    /// Keep an entry only for a query that is read again. Do not keep the query itself.
    fn entry(&self, query: &Bound<'_, PyAny>, terminal: &str) -> PyResult<Option<Arc<Prebuilt>>> {
        let py = query.py();
        let Some((key, anchors)) = self.anchors(query, terminal) else {
            return Ok(None);
        };
        let mut table = locked(&self.table);
        if let Some(entry) = table.queries.get(&key) {
            return Ok(Some(entry.clone()));
        }
        if table.queries.len() >= QUERIES {
            // A new query must not replace one that is still in use. Its snapshot has a cost.
            table.refused += 1;
            let unused: Vec<_> = if table.refused.is_multiple_of(PATIENCE) {
                table
                    .queries
                    .extract_if(|_, entry| !entry.used.swap(false, Ordering::Relaxed))
                    .collect()
            } else {
                Vec::new()
            };
            drop(table);
            drop(unused);
            return Ok(None);
        }
        drop(table);
        let references = anchors
            .iter()
            .map(|item| PyWeakrefReference::new(item).map(Bound::unbind))
            .collect::<PyResult<Vec<_>>>()?;
        if !self.see(py, key, references) {
            return Ok(None);
        }
        let mut callbacks = Vec::with_capacity(anchors.len());
        for item in &anchors {
            let release = Bound::new(
                py,
                Release {
                    key,
                    table: self.table.clone(),
                },
            )?;
            callbacks.push(PyWeakrefReference::new_with(item, release)?.unbind());
        }
        let entry = Arc::new(Prebuilt {
            _anchors: callbacks,
            variants: Mutex::default(),
            credits: AtomicU8::new(CREDITS),
            used: AtomicBool::new(true),
        });
        // Another thread can add the same query.
        let replaced = locked(&self.table).queries.insert(key, entry.clone());
        drop(replaced);
        Ok(Some(entry))
    }
}
