//! Check live Django class dictionaries without binding their descriptors.

use pyo3::exceptions::PyKeyError;
use pyo3::intern;
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyFrozenSet, PyMappingProxy, PyString, PyTuple, PyType};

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

/// Python checks the classes before inspecting instance dictionaries. A
/// field or its cached Col may be mutated or replaced between queries.
#[pyclass(frozen, name = "_OrmFieldGuard", module = "django_bolt._core")]
struct FieldGuard {
    col: Py<PyType>,
    field_ok: Py<PyAny>,
    col_ok: Py<PyAny>,
}

fn matches(
    data: &Bound<'_, PyDict>,
    name: &Bound<'_, PyString>,
    expected: &Bound<'_, PyAny>,
) -> PyResult<bool> {
    Ok(data.get_item(name)?.is_some_and(|value| value.is(expected)))
}

#[pymethods]
impl FieldGuard {
    #[new]
    fn new(
        col: Py<PyType>,
        fields: &Bound<'_, PyFrozenSet>,
        columns: &Bound<'_, PyFrozenSet>,
    ) -> PyResult<Self> {
        Ok(Self {
            col,
            field_ok: fields.getattr("isdisjoint")?.unbind(),
            col_ok: columns.getattr("isdisjoint")?.unbind(),
        })
    }

    #[pyo3(signature = (field, cls, table, model, column=None))]
    fn ordinary(
        &self,
        field: &Bound<'_, PyAny>,
        cls: &Bound<'_, PyAny>,
        table: &Bound<'_, PyAny>,
        model: &Bound<'_, PyAny>,
        column: Option<&Bound<'_, PyTuple>>,
    ) -> PyResult<bool> {
        if !field.get_type().is(cls) {
            return Ok(false);
        }
        let py = field.py();
        let dict = intern!(py, "__dict__");
        let attrs = field.getattr(dict)?;
        let Ok(attrs) = attrs.cast_exact::<PyDict>() else {
            return Ok(false);
        };
        if !matches(attrs, intern!(py, "model"), model)?
            || !matches(attrs, intern!(py, "concrete"), &PyBool::new(py, true))?
            || !self.field_ok.bind(py).call1((attrs,))?.is_truthy()?
        {
            return Ok(false);
        }
        if let Some(column) = column {
            for (name, i) in [
                (intern!(py, "name"), 0),
                (intern!(py, "attname"), 1),
                (intern!(py, "column"), 2),
                (intern!(py, "null"), 4),
            ] {
                let expected = column.get_borrowed_item(i)?;
                if !matches(attrs, name, &expected)? {
                    return Ok(false);
                }
            }
        }
        let Some(col) = attrs.get_item(intern!(py, "cached_col"))? else {
            return Ok(true);
        };
        if !col.is_exact_instance(self.col.bind(py)) {
            return Ok(false);
        }
        let attrs = col.getattr(dict)?;
        let Ok(attrs) = attrs.cast_exact::<PyDict>() else {
            return Ok(false);
        };
        Ok(matches(attrs, intern!(py, "target"), field)?
            && matches(attrs, intern!(py, "output_field"), field)?
            && matches(attrs, intern!(py, "alias"), table)?
            && self.col_ok.bind(py).call1((attrs,))?.is_truthy()?)
    }

    fn unchanged(
        &self,
        fields: &Bound<'_, PyTuple>,
        columns: &Bound<'_, PyTuple>,
        table: &Bound<'_, PyAny>,
        model: &Bound<'_, PyAny>,
    ) -> PyResult<bool> {
        if fields.len() != columns.len() {
            return Ok(false);
        }
        for (field, row) in fields.iter_borrowed().zip(columns.iter_borrowed()) {
            let row = row.cast::<PyTuple>()?;
            let cls = row.get_borrowed_item(1)?;
            let column = row.get_borrowed_item(2)?.cast::<PyTuple>()?;
            if !field.is(row.get_borrowed_item(0)?)
                || !self.ordinary(&field, &cls, table, model, Some(&column))?
            {
                return Ok(false);
            }
        }
        Ok(true)
    }
}

/// Match classes by identity. Looking up an unknown type as a dictionary
/// key can invoke a custom metaclass's hash or comparison method.
type FieldRule = (Py<PyType>, Py<PyType>, Option<Py<Guard>>, bool);

#[pyclass(frozen, name = "_OrmRowGuard", module = "django_bolt._core")]
struct RowGuard(Vec<FieldRule>);

#[pymethods]
impl RowGuard {
    #[new]
    fn new(rules: Vec<FieldRule>) -> Self {
        Self(rules)
    }

    /// Django can replace a field or its descriptor while a query is in flight.
    fn unchanged(
        &self,
        attrs: &Bound<'_, PyMappingProxy>,
        fields: &Bound<'_, PyTuple>,
        names: &Bound<'_, PyTuple>,
    ) -> PyResult<bool> {
        if fields.len() != names.len() {
            return Ok(false);
        }
        let py = attrs.py();
        let mut checked = None;
        for (field, name) in fields.iter_borrowed().zip(names.iter_borrowed()) {
            let cls = field.get_type();
            let Some((_, expected, hooks, relation)) =
                self.0.iter().find(|(kind, ..)| cls.is(kind.bind(py)))
            else {
                return Ok(false);
            };
            if let Some(guard) = hooks {
                if checked != Some(guard.as_ptr()) && !guard.get().unchanged(py)? {
                    return Ok(false);
                }
                checked = Some(guard.as_ptr());
            }
            if !name.is_exact_instance_of::<PyString>() {
                return Ok(false);
            }
            let descriptor = match attrs.get_item(&name) {
                Ok(d) if d.is_exact_instance(expected.bind(py)) => d,
                Ok(_) => return Ok(false),
                Err(e) if e.is_instance_of::<PyKeyError>(py) => return Ok(false),
                Err(e) => return Err(e),
            };
            if !descriptor
                .getattr_opt(intern!(py, "field"))?
                .is_some_and(|f| f.is(&field))
            {
                return Ok(false);
            }
            let data = field.getattr(intern!(py, "__dict__"))?;
            let Ok(data) = data.cast_exact::<PyDict>() else {
                return Ok(false);
            };
            if *relation && data.contains(intern!(py, "is_cached"))? {
                return Ok(false);
            }
            let Some(attname) = data.get_item(intern!(py, "attname"))? else {
                return Ok(false);
            };
            if !attname.is(&name)
                && (!attname.is_exact_instance_of::<PyString>() || !attname.eq(&name)?)
            {
                return Ok(false);
            }
        }
        Ok(true)
    }
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<Guard>()?;
    m.add_class::<RowGuard>()?;
    m.add_class::<FieldGuard>()
}

#[cfg(test)]
mod tests {
    use super::*;
    use pyo3::types::PyDict;

    #[test]
    fn compares_row_descriptors_again_for_each_batch() -> PyResult<()> {
        Python::initialize();
        Python::attach(|py| {
            let module = PyModule::new(py, "guard")?;
            register(&module)?;
            py.run(
                cr#"
class Field:
    pass

class Descriptor:
    pass

class Model:
    key = Descriptor()

class Surprise:
    def __eq__(self, other):
        raise AssertionError("unexpected comparison")

field = Model.key.field = Field()
field.attname = "key"
hooks = _OrmGuard(((vars(Descriptor), frozenset({"__set__"}), ()),))
guard = _OrmRowGuard(((Field, Descriptor, hooks, True),))
args = (vars(Model), (field,), ("key",))
assert guard.unchanged(*args)
assert not guard.unchanged(vars(Model), (), ("key",))
assert not guard.unchanged(vars(Model), (field,), (Surprise(),))
field.is_cached = object()
assert not guard.unchanged(*args)
del field.is_cached
Descriptor.__set__ = object()
assert not guard.unchanged(*args)
del Descriptor.__set__
field.attname = Surprise()
assert not guard.unchanged(*args)
field.attname = "key"
assert guard.unchanged(*args)
Model.key = Descriptor()
assert not guard.unchanged(*args)
del Model.key
assert not guard.unchanged(*args)
"#,
                Some(&module.dict()),
                None,
            )
        })
    }

    #[test]
    fn checks_the_current_field_and_column_without_calling_equality() -> PyResult<()> {
        Python::initialize();
        Python::attach(|py| {
            let module = PyModule::new(py, "guard")?;
            register(&module)?;
            py.run(
                cr#"
class Field:
    def __eq__(self, other):
        raise AssertionError("called equality")

class Col:
    pass

guard = _OrmFieldGuard(Col, frozenset({"get_col"}), frozenset({"as_sql"}))
table, model = "table", object()
field = Field()
field.model, field.concrete = model, True
field.name, field.attname, field.column, field.null = "id", "id", "id", False
columns = ((field, Field, (field.name, field.attname, field.column, "auto", False), {}),)
assert guard.unchanged((field,), columns, table, model)
assert not guard.unchanged((Field(),), columns, table, model)
assert not guard.unchanged((), columns, table, model)
field.column = Field()
assert not guard.unchanged((field,), columns, table, model)
field.column = field.name
col = field.cached_col = Col()
col.target, col.output_field, col.alias = field, field, table
assert guard.unchanged((field,), columns, table, model)
col.output_field = Field()
assert not guard.ordinary(field, Field, table, model)
col.output_field = field
col.as_sql = object()
assert not guard.unchanged((field,), columns, table, model)
del col.as_sql
assert guard.ordinary(field, Field, table, model)
field.get_col = object()
assert not guard.ordinary(field, Field, table, model)
"#,
                Some(&module.dict()),
                None,
            )
        })
    }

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
