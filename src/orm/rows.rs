//! Build Django results from rows that PostgreSQL has already decoded.

use pyo3::exceptions::PyValueError;
use pyo3::intern;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyTuple, PyType};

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

/// Python checks the model, descriptors, and signals before it calls this function.
/// The input can also be the iterator from Django's compiler after field conversion.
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
    let py = rows.py();
    let allocate = py.get_type::<PyAny>().getattr(intern!(py, "__new__"))?;
    let dict_name = intern!(py, "__dict__");
    let state_name = intern!(py, "_state");
    let adding_name = intern!(py, "adding");
    let db_name = intern!(py, "db");
    let mode_name = intern!(py, "fetch_mode");
    let result = PyList::empty(py);
    for row in rows.try_iter()? {
        let row = row?;
        let row = row.cast::<PyTuple>()?;
        check_width(row, names.len())?;

        let obj = allocate.call1((model,))?;
        let state = state_type.call0()?;
        // New objects have no relation cache to clear on foreign key assignment.
        let data = obj.getattr(dict_name)?;
        let data = data.cast::<PyDict>()?;
        data.set_item(state_name, &state)?;
        for (name, value) in names.iter_borrowed().zip(row.iter_borrowed()) {
            if !value.is(deferred) {
                data.set_item(name, value)?;
            }
        }
        state.setattr(adding_name, false)?;
        state.setattr(db_name, alias)?;
        if !mode.is_none() {
            state.setattr(mode_name, mode)?;
        }
        result.append(obj)?;
    }
    Ok(result)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(_orm_dict_rows, m)?)?;
    m.add_function(wrap_pyfunction!(_orm_model_rows, m)?)?;
    Ok(())
}
