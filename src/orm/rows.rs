//! Build Django results from rows that PostgreSQL has already decoded.

use pyo3::exceptions::PyValueError;
use pyo3::intern;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyString, PyTuple, PyType};

fn check_width(row: &Bound<'_, PyTuple>, count: usize) -> PyResult<()> {
    if row.len() != count {
        return Err(PyValueError::new_err(
            "Unexpected number of columns in an ORM row",
        ));
    }
    Ok(())
}

#[pyfunction]
fn _orm_dict_rows<'py>(
    names: &Bound<'py, PyTuple>,
    rows: &Bound<'py, PyList>,
) -> PyResult<Bound<'py, PyList>> {
    let py = rows.py();
    let result = PyList::empty(py);
    for row in rows.iter() {
        let row = row.cast::<PyTuple>()?;
        check_width(row, names.len())?;
        let values = PyDict::new(py);
        for (name, value) in names.iter_borrowed().zip(row.iter_borrowed()) {
            values.set_item(name, value)?;
        }
        result.append(values)?;
    }
    Ok(result)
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
    let py = rows.py();
    let result = PyList::empty(py);
    for row in rows.iter() {
        let row = row.cast::<PyTuple>()?;
        let mut values: Vec<_> = row.iter().collect();
        for (index, convert, col) in &columns {
            let value = values.get_mut(*index).ok_or_else(|| {
                PyValueError::new_err("Unexpected number of columns in an ORM row")
            })?;
            *value = convert.call1((&*value, col, connection))?;
        }
        result.append(PyTuple::new(py, values)?)?;
    }
    Ok(result)
}

/// Share the constructor and attribute names across the entire batch.
struct Factory<'a, 'py> {
    new: Bound<'py, PyAny>,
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
        Ok(Self {
            new: py.get_type::<PyAny>().getattr(intern!(py, "__new__"))?,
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
    ) -> PyResult<Bound<'py, PyAny>> {
        let obj = self.new.call1((model,))?;
        let state = self.state.call0()?;
        let data = obj.getattr(self.dict_name)?;
        let data = data.cast::<PyDict>()?;
        data.set_item(self.state_name, &state)?;
        for (i, name) in names.iter_borrowed().enumerate() {
            let value = row.get_borrowed_item(start + i)?;
            if !value.is(self.deferred) {
                data.set_item(name, value)?;
            }
        }
        state.setattr(self.adding_name, false)?;
        state.setattr(self.db_name, self.db)?;
        if !self.mode.is_none() {
            state.setattr(self.mode_name, self.mode)?;
        }
        Ok(obj)
    }
}

/// Also accept Django's iterator when its compiler converts fields first.
#[pyfunction]
fn _orm_model_rows<'py>(
    model: &Bound<'py, PyType>,
    names: &Bound<'py, PyTuple>,
    rows: &Bound<'py, PyAny>,
    alias: &Bound<'py, PyAny>,
    state_type: &Bound<'py, PyType>,
    mode: &Bound<'py, PyAny>,
    deferred: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyList>> {
    let factory = Factory::new(state_type, alias, mode, deferred)?;
    let result = PyList::empty(rows.py());
    for row in rows.try_iter()? {
        let row = row?;
        let row = row.cast::<PyTuple>()?;
        check_width(row, names.len())?;
        result.append(factory.build(model, names, row, 0)?)?;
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
    let cache = intern!(py, "fields_cache");
    let mut objects = Vec::with_capacity(links.len() + 1);
    for row in rows.try_iter()? {
        let row = row?;
        let row = row.cast::<PyTuple>()?;
        check_width(row, width)?;
        objects.clear();
        objects.push(factory.build(&root.0, &root.1, row, 0)?);
        let mut start = root.1.len();
        for (parent, model, names, pk, _, _) in &links {
            let child =
                if objects[*parent].is_none() || row.get_borrowed_item(start + pk)?.is_none() {
                    py.None().into_bound(py)
                } else {
                    factory.build(model, names, row, start)?
                };
            objects.push(child);
            start += names.len();
        }
        for &i in &order {
            let (parent, _, _, _, local, remote) = &links[i - 1];
            let parent = &objects[*parent];
            if parent.is_none() {
                continue;
            }
            let child = &objects[i];
            parent
                .getattr(factory.state_name)?
                .getattr(cache)?
                .set_item(local, child)?;
            if let Some(remote) = remote
                && !child.is_none()
            {
                child
                    .getattr(factory.state_name)?
                    .getattr(cache)?
                    .set_item(remote, parent)?;
            }
        }
        result.append(&objects[0])?;
    }
    Ok(result)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(_orm_dict_rows, m)?)?;
    m.add_function(wrap_pyfunction!(_orm_convert_rows, m)?)?;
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
