//! Build Django results from rows that PostgreSQL has already decoded.

use pyo3::exceptions::PyValueError;
use pyo3::intern;
use pyo3::prelude::*;
use pyo3::sync::PyOnceLock;
use pyo3::types::{PyDict, PyList, PyString, PyTuple, PyType};

fn check_width(width: usize, count: usize) -> PyResult<()> {
    if width != count {
        return Err(PyValueError::new_err(
            "Unexpected number of columns in an ORM row",
        ));
    }
    Ok(())
}

/// A Python type, or a function that converts a date.
type Cast<'py> = (usize, Bound<'py, PyAny>);

fn numeric_cast<'py>(
    value: Borrowed<'_, 'py, PyAny>,
    convert: &Bound<'py, PyAny>,
) -> PyResult<Option<Bound<'py, PyAny>>> {
    if value.is_none() || value.get_type().is(convert) {
        Ok(None)
    } else {
        convert.call1((value,)).map(Some)
    }
}

// Let PyList::new propagate the first row error while filling the final list.
struct BuiltRow<'py, T>(PyResult<Bound<'py, T>>);

impl<'py, T> IntoPyObject<'py> for BuiltRow<'py, T> {
    type Target = T;
    type Output = Bound<'py, T>;
    type Error = PyErr;

    fn into_pyobject(self, _py: Python<'py>) -> PyResult<Self::Output> {
        self.0
    }
}

fn build_batch<'py, T>(
    rows: &Bound<'py, PyList>,
    build: impl Fn(&Bound<'py, PyTuple>) -> PyResult<Bound<'py, T>>,
) -> PyResult<Bound<'py, PyList>> {
    // Index a fixed range. A converter can run Python and change the source list.
    let items = (0..rows.len()).map(|index| {
        BuiltRow(
            rows.get_item(index)
                .and_then(|row| build(row.cast::<PyTuple>()?)),
        )
    });
    PyList::new(rows.py(), items)
}

#[pyfunction]
#[pyo3(signature = (names, rows, casts=None))]
fn _orm_dict_rows<'py>(
    names: &Bound<'py, PyTuple>,
    rows: &Bound<'py, PyList>,
    casts: Option<Vec<Cast<'py>>>,
) -> PyResult<Bound<'py, PyList>> {
    let casts = casts.as_deref().unwrap_or_default();
    // With only a few rows, reading the tuple again is cheaper than a second allocation.
    if rows.len() < 6 {
        return build_batch(rows, |row| dictionary(names.iter_borrowed(), row, casts));
    }
    let names: Vec<_> = names.iter_borrowed().collect();
    build_batch(rows, |row| dictionary(names.iter().copied(), row, casts))
}

fn dictionary<'a, 'py: 'a>(
    names: impl ExactSizeIterator<Item = Borrowed<'a, 'py, PyAny>>,
    row: &Bound<'py, PyTuple>,
    casts: &[Cast<'py>],
) -> PyResult<Bound<'py, PyDict>> {
    let columns = row.iter_borrowed();
    check_width(columns.len(), names.len())?;
    let values = PyDict::new(row.py());
    let pairs = names.zip(columns);
    if casts.is_empty() {
        for (name, value) in pairs {
            values.set_item(name, value)?;
        }
        return Ok(values);
    }

    // Annotation shape emits numeric conversions in SELECT order.
    let mut remaining = casts;
    for (index, (name, value)) in pairs.enumerate() {
        if let Some(((position, convert), rest)) = remaining.split_first()
            && *position == index
        {
            remaining = rest;
            if let Some(converted) = numeric_cast(value, convert)? {
                values.set_item(name, converted)?;
                continue;
            }
        }
        values.set_item(name, value)?;
    }
    if !remaining.is_empty() {
        return Err(PyValueError::new_err("Invalid ORM cast column"));
    }
    Ok(values)
}

/// PostgreSQL can already return the exact numeric type of an annotation.
/// Copy the batch and each affected tuple only when a value needs a cast.
#[pyfunction]
fn _orm_cast_rows<'py>(
    rows: &Bound<'py, PyList>,
    casts: Vec<Cast<'py>>,
) -> PyResult<Bound<'py, PyList>> {
    let mut result = None;
    for (i, row) in rows.iter().enumerate() {
        let row = row.cast::<PyTuple>()?;
        let mut values: Option<Vec<_>> = None;
        for (index, convert) in &casts {
            let value = row.get_borrowed_item(*index)?;
            if let Some(converted) = numeric_cast(value, convert)? {
                let values = values.get_or_insert_with(|| row.iter().collect());
                values[*index] = converted;
            }
        }
        if let Some(values) = values {
            let output = result.get_or_insert_with(|| rows.get_slice(0, rows.len()));
            output.set_item(i, PyTuple::new(rows.py(), values)?)?;
        }
    }
    Ok(result.unwrap_or_else(|| rows.clone()))
}

type Converter<'py> = (usize, Bound<'py, PyAny>, Bound<'py, PyAny>);

/// Keep Django's column converters. They receive each value, the original Col
/// and the connection, in SELECT order. Never modify a driver's result tuple.
#[pyfunction]
fn _orm_convert_rows<'py>(
    rows: &Bound<'py, PyList>,
    columns: Vec<Converter<'py>>,
    connection: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyList>> {
    build_batch(rows, |row| {
        let mut values: Vec<_> = row.iter().collect();
        for (index, convert, col) in &columns {
            let value = values.get_mut(*index).ok_or_else(|| {
                PyValueError::new_err("Unexpected number of columns in an ORM row")
            })?;
            *value = convert.call1((&*value, col, connection))?;
        }
        PyTuple::new(row.py(), values)
    })
}

struct Instance<'py> {
    object: Bound<'py, PyAny>,
    state: Bound<'py, PyAny>,
    cache: Option<Bound<'py, PyDict>>,
}

impl<'py> Instance<'py> {
    /// Create Django's cache only when the first relationship needs it.
    fn attach(&mut self, name: &Bound<'py, PyString>, child: &Bound<'py, PyAny>) -> PyResult<()> {
        let cache = match self.cache.as_ref() {
            Some(cache) => cache,
            None => {
                let py = self.object.py();
                let cache = PyDict::new(py);
                self.state.setattr(intern!(py, "fields_cache"), &cache)?;
                self.cache.insert(cache)
            }
        };
        cache.set_item(name, child)
    }
}

/// Share the constructor and attribute names across the entire batch.
struct Factory<'a, 'py> {
    new: &'py Bound<'py, PyAny>,
    state: &'a Bound<'py, PyType>,
    db: &'a Bound<'py, PyAny>,
    mode: &'a Bound<'py, PyAny>,
    deferred: &'a Bound<'py, PyAny>,
    dict_name: &'py Bound<'py, PyString>,
    state_name: &'py Bound<'py, PyString>,
    adding_name: &'py Bound<'py, PyString>,
    db_name: &'py Bound<'py, PyString>,
    mode_name: &'py Bound<'py, PyString>,
}

impl<'a, 'py> Factory<'a, 'py> {
    fn new(
        state: &'a Bound<'py, PyType>,
        db: &'a Bound<'py, PyAny>,
        mode: &'a Bound<'py, PyAny>,
        deferred: &'a Bound<'py, PyAny>,
    ) -> PyResult<Self> {
        let py = db.py();
        // object.__new__ belongs to an immutable built-in type.
        static NEW: PyOnceLock<Py<PyAny>> = PyOnceLock::new();
        let new = NEW.get_or_try_init(py, || {
            py.get_type::<PyAny>().getattr("__new__").map(Bound::unbind)
        })?;
        Ok(Self {
            new: new.bind(py),
            state,
            db,
            mode,
            deferred,
            dict_name: intern!(py, "__dict__"),
            state_name: intern!(py, "_state"),
            adding_name: intern!(py, "adding"),
            db_name: intern!(py, "db"),
            mode_name: intern!(py, "fetch_mode"),
        })
    }

    /// Python checks model constructors, descriptors and signals before each batch.
    fn build(
        &self,
        model: &Bound<'py, PyType>,
        names: &Bound<'py, PyTuple>,
        row: &Bound<'py, PyTuple>,
        start: usize,
        scalar: bool,
    ) -> PyResult<Instance<'py>> {
        let obj = self.new.call1((model,))?;
        let state = self.state.call0()?;
        // Plain descriptors have no setter. Keep attribute storage inline
        // until something asks for __dict__. Skip file and relation setters.
        let data = if scalar {
            obj.setattr(self.state_name, &state)?;
            None
        } else {
            let data = obj.getattr(self.dict_name)?.cast_into::<PyDict>()?;
            data.set_item(self.state_name, &state)?;
            Some(data)
        };
        for (i, name) in names.iter_borrowed().enumerate() {
            let value = row.get_borrowed_item(start + i)?;
            if value.is(self.deferred) {
                continue;
            }
            match &data {
                Some(data) => data.set_item(name, value)?,
                None => obj.setattr(name.cast::<PyString>()?, value)?,
            }
        }
        state.setattr(self.adding_name, false)?;
        state.setattr(self.db_name, self.db)?;
        if !self.mode.is_none() {
            state.setattr(self.mode_name, self.mode)?;
        }
        Ok(Instance {
            object: obj,
            state,
            cache: None,
        })
    }
}

/// Also accept Django's iterator when its compiler converts fields first.
#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn _orm_model_rows<'py>(
    model: &Bound<'py, PyType>,
    names: &Bound<'py, PyTuple>,
    rows: &Bound<'py, PyAny>,
    alias: &Bound<'py, PyAny>,
    state_type: &Bound<'py, PyType>,
    mode: &Bound<'py, PyAny>,
    deferred: &Bound<'py, PyAny>,
    scalar: bool,
) -> PyResult<Bound<'py, PyList>> {
    let factory = Factory::new(state_type, alias, mode, deferred)?;
    let build = |row: &Bound<'py, PyTuple>| {
        check_width(row.len(), names.len())?;
        Ok(factory.build(model, names, row, 0, scalar)?.object)
    };
    if let Ok(batch) = rows.cast_exact::<PyList>() {
        return build_batch(batch, build);
    }
    let result = PyList::empty(rows.py());
    for row in rows.try_iter()? {
        result.append(build(row?.cast::<PyTuple>()?)?)?;
    }
    Ok(result)
}

type Model<'py> = (Bound<'py, PyType>, Bound<'py, PyTuple>);
type Relation<'py> = (
    usize, // Index of the parent. Zero identifies the root.
    Bound<'py, PyType>,
    Bound<'py, PyTuple>,
    usize, // Position of the primary key inside the child.
    Bound<'py, PyString>,
    Option<Bound<'py, PyString>>,
);

/// Django's RelatedPopulator attaches a child after its descendants. Preserve
/// this order when a one-to-one relation points back to an earlier model.
fn attachment_order(parents: impl Iterator<Item = usize>) -> PyResult<Vec<usize>> {
    let mut path = Vec::new();
    let mut order = Vec::new();
    for (i, parent) in parents.enumerate() {
        while path.last().copied().unwrap_or(0) != parent {
            let child = path
                .pop()
                .ok_or_else(|| PyValueError::new_err("Invalid parent in an ORM relationship"))?;
            order.push(child);
        }
        path.push(i + 1);
    }
    order.extend(path.into_iter().rev());
    Ok(order)
}

/// Build a tree for each row. A missing related primary key marks an empty
/// outer join. Cache that absence to avoid a second query on access.
#[pyfunction]
fn _orm_related_rows<'py>(
    root: Model<'py>,
    links: Vec<Relation<'py>>,
    rows: &Bound<'py, PyAny>,
    alias: &Bound<'py, PyAny>,
    state_type: &Bound<'py, PyType>,
    mode: &Bound<'py, PyAny>,
    deferred: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyList>> {
    let py = rows.py();
    let factory = Factory::new(state_type, alias, mode, deferred)?;
    let order = attachment_order(links.iter().map(|link| link.0))?;
    let mut width = root.1.len();
    for (_, _, names, pk, _, _) in &links {
        if *pk >= names.len() {
            return Err(PyValueError::new_err(
                "Invalid primary key in an ORM relationship",
            ));
        }
        width = width
            .checked_add(names.len())
            .ok_or_else(|| PyValueError::new_err("Too many ORM columns"))?;
    }
    let result = PyList::empty(py);
    let missing = py.None().into_bound(py);
    let mut objects = Vec::with_capacity(links.len() + 1);
    for row in rows.try_iter()? {
        let row = row?;
        let row = row.cast::<PyTuple>()?;
        check_width(row.len(), width)?;
        objects.clear();
        let instance = factory.build(&root.0, &root.1, row, 0, false)?;
        result.append(&instance.object)?;
        objects.push(Some(instance));
        let mut start = root.1.len();
        for (parent, model, names, pk, _, _) in &links {
            let child =
                if objects[*parent].is_none() || row.get_borrowed_item(start + pk)?.is_none() {
                    None
                } else {
                    Some(factory.build(model, names, row, start, false)?)
                };
            objects.push(child);
            start += names.len();
        }
        for &i in &order {
            let (parent, _, _, _, local, remote) = &links[i - 1];
            let (parents, children) = objects.split_at_mut(i);
            let Some(parent) = &mut parents[*parent] else {
                continue;
            };
            if let Some(child) = &mut children[0] {
                parent.attach(local, &child.object)?;
                if let Some(remote) = remote {
                    child.attach(remote, &parent.object)?;
                }
            } else {
                parent.attach(local, &missing)?;
            }
        }
    }
    Ok(result)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(_orm_dict_rows, m)?)?;
    m.add_function(wrap_pyfunction!(_orm_convert_rows, m)?)?;
    m.add_function(wrap_pyfunction!(_orm_cast_rows, m)?)?;
    m.add_function(wrap_pyfunction!(_orm_model_rows, m)?)?;
    m.add_function(wrap_pyfunction!(_orm_related_rows, m)?)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn populate_descendants_before_their_parent_in_column_order() {
        let order = attachment_order([0, 1, 2, 1, 0, 5].into_iter()).unwrap();
        assert_eq!(order, [3, 2, 4, 1, 6, 5]);
        assert!(attachment_order([0, 4].into_iter()).is_err());
        assert!(attachment_order([0, 0, 1].into_iter()).is_err());
    }
}
