//! Check live Django class dictionaries without binding their descriptors.

use pyo3::exceptions::PyKeyError;
use pyo3::prelude::*;
use pyo3::types::{PyFrozenSet, PyMappingProxy, PyString};

type Entries = Vec<(Py<PyString>, Py<PyAny>)>;
type Input<'py> = (Py<PyMappingProxy>, Bound<'py, PyFrozenSet>, Entries);

struct Hooks {
    attrs: Py<PyMappingProxy>,
    absent: Vec<Py<PyString>>,
    present: Entries,
}

#[pyclass(frozen, name = "_OrmGuard", module = "django_bolt._core")]
struct Guard(Vec<Hooks>);

#[pymethods]
impl Guard {
    #[new]
    fn new(rows: Vec<Input<'_>>) -> PyResult<Self> {
        let mut checks = Vec::with_capacity(rows.len());
        for (attrs, names, present) in rows {
            let absent = names
                .iter()
                .map(|key| key.cast_into::<PyString>().map(Bound::unbind))
                .collect::<Result<_, _>>()?;
            checks.push(Hooks {
                attrs,
                absent,
                present,
            });
        }
        Ok(Self(checks))
    }

    fn unchanged(&self, py: Python<'_>) -> PyResult<bool> {
        for hooks in &self.0 {
            let attrs = hooks.attrs.bind(py);
            for name in &hooks.absent {
                if attrs.contains(name.bind(py))? {
                    return Ok(false);
                }
            }
            for (name, expected) in &hooks.present {
                match attrs.get_item(name.bind(py)) {
                    Ok(value) if value.is(expected.bind(py)) => {}
                    Ok(_) => return Ok(false),
                    Err(e) if e.is_instance_of::<PyKeyError>(py) => return Ok(false),
                    Err(e) => return Err(e),
                }
            }
        }
        Ok(true)
    }
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<Guard>()
}

#[cfg(test)]
mod tests {
    use super::*;
    use pyo3::types::PyDict;

    #[test]
    fn detects_added_removed_and_replaced_hooks_without_binding_them() -> PyResult<()> {
        Python::initialize();
        Python::attach(|py| {
            let globals = PyDict::new(py);
            globals.set_item("Guard", py.get_type::<Guard>())?;
            py.run(
                cr#"
class Hook:
    def __get__(self, obj, owner):
        raise AssertionError("bound a descriptor")
    def __eq__(self, other):
        raise AssertionError("called equality")

class Field:
    get_col = Hook()

original = vars(Field)["get_col"]
guard = Guard(((vars(Field), frozenset({"as_sql"}), (("get_col", original),)),))
assert guard.unchanged()
Field.get_col = Hook()
assert not guard.unchanged()
del Field.get_col
assert not guard.unchanged()
Field.get_col = original
assert guard.unchanged()
Field.as_sql = Hook()
assert not guard.unchanged()
del Field.as_sql
assert guard.unchanged()
"#,
                Some(&globals),
                None,
            )
        })
    }
}
