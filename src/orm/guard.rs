//! Check live Django class dictionaries without binding their descriptors.

mod conditions;
mod reuse;
mod tree;
#[cfg(not(Py_GIL_DISABLED))]
mod watch;

use pyo3::exceptions::PyKeyError;
use pyo3::intern;
use pyo3::prelude::*;
use pyo3::sync::critical_section::with_critical_section;
use pyo3::types::{
    PyBool, PyDict, PyFrozenSet, PyIterator, PyList, PyMappingProxy, PySet, PyString, PyTuple,
    PyType,
};
use std::sync::Arc;

type Entries = Vec<(Py<PyString>, Py<PyAny>)>;
type Input<'py> = (Bound<'py, PyAny>, Bound<'py, PyFrozenSet>, Entries);

struct Hooks {
    #[cfg(not(Py_GIL_DISABLED))]
    owner: Option<Py<PyType>>,
    attrs: Py<PyMappingProxy>,
    absent: Vec<Py<PyString>>,
    present: Entries,
}

struct Checks {
    rows: Vec<Hooks>,
    #[cfg(not(Py_GIL_DISABLED))]
    classes: pyo3::sync::PyOnceLock<watch::Classes>,
    // One Django entry point may be intercepted by Bolt itself. Only the
    // exact captured object and its own replacement are interchangeable.
    replacement: Option<(Py<PyAny>, Py<PyAny>)>,
}

// A reused plan keeps the checks of its first inspection.
#[pyclass(frozen, name = "_OrmGuard", module = "django_bolt._core")]
struct Guard(Arc<Checks>);

#[pymethods]
impl Guard {
    #[new]
    #[pyo3(signature = (rows, *, replacement=None))]
    fn new(rows: Vec<Input<'_>>, replacement: Option<(Py<PyAny>, Py<PyAny>)>) -> PyResult<Self> {
        let mut checks = Vec::with_capacity(rows.len());
        for (source, names, present) in rows {
            // Only an exact type has an unambiguous class dictionary.
            // A custom metaclass can implement __dict__ itself.
            let owner = source.cast_exact::<PyType>().ok();
            let attrs = match owner {
                Some(class) => class.getattr(intern!(source.py(), "__dict__"))?,
                None => source.clone(),
            }
            .cast_into_exact::<PyMappingProxy>()?
            .unbind();
            let absent = names
                .iter()
                .map(|key| key.cast_into::<PyString>().map(Bound::unbind))
                .collect::<Result<_, _>>()?;
            checks.push(Hooks {
                #[cfg(not(Py_GIL_DISABLED))]
                owner: owner.map(|class| class.clone().unbind()),
                attrs,
                absent,
                present,
            });
        }
        Ok(Self(Arc::new(Checks {
            rows: checks,
            #[cfg(not(Py_GIL_DISABLED))]
            classes: pyo3::sync::PyOnceLock::new(),
            replacement,
        })))
    }

    fn unchanged(&self, py: Python<'_>) -> PyResult<bool> {
        let unchanged = self.0.unchanged(py)?;
        reuse::trace(&self.0, unchanged);
        Ok(unchanged)
    }

    /// Check without a record for the reuse of a plan. The caller accepts some
    /// other states too, and checks them again at each read.
    fn holds(&self, py: Python<'_>) -> PyResult<bool> {
        self.0.unchanged(py)
    }
}

impl Checks {
    fn unchanged(&self, py: Python<'_>) -> PyResult<bool> {
        #[cfg(not(Py_GIL_DISABLED))]
        if let Some(classes) = watch::Classes::get(py, &self.classes, &self.rows)? {
            let writes = classes.writes();
            let epoch = classes.epoch();
            if classes.valid(epoch) {
                for index in classes.live() {
                    if !self.check(py, &self.rows[index])? {
                        return Ok(false);
                    }
                }
                // A live mapping lookup can itself run application code.
                return Ok(writes == classes.writes());
            }
            if !self.check_all(py)? {
                return Ok(false);
            }
            classes.remember(py, epoch);
            return Ok(writes == classes.writes());
        }
        self.check_all(py)
    }

    fn check_all(&self, py: Python<'_>) -> PyResult<bool> {
        for row in &self.rows {
            if !self.check(py, row)? {
                return Ok(false);
            }
        }
        Ok(true)
    }

    fn check(&self, py: Python<'_>, hooks: &Hooks) -> PyResult<bool> {
        let attrs = hooks.attrs.bind(py);
        for name in &hooks.absent {
            if attrs.contains(name.bind(py))? {
                return Ok(false);
            }
        }
        for (name, expected) in &hooks.present {
            match attrs.get_item(name.bind(py)) {
                Ok(value) if value.is(expected.bind(py)) => {}
                Ok(value)
                    if self
                        .replacement
                        .as_ref()
                        .is_some_and(|(original, replacement)| {
                            expected.is(original) && value.is(replacement.bind(py))
                        }) => {}
                Ok(_) => return Ok(false),
                Err(e) if e.is_instance_of::<PyKeyError>(py) => return Ok(false),
                Err(e) => return Err(e),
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

/// The scalar subset of _orm_eligibility._field(). Keep the classes alive
/// and compare by identity: hashing a custom metaclass can run user code.
#[pyclass(frozen, name = "_OrmScalarFields", module = "django_bolt._core")]
struct ScalarFields {
    classes: Vec<Py<PyType>>,
    field_ok: Py<PyAny>,
    col_ok: Py<PyAny>,
}

#[pymethods]
impl ScalarFields {
    #[new]
    fn new(classes: Vec<Py<PyType>>, field_ok: Py<PyAny>, col_ok: Py<PyAny>) -> Self {
        Self {
            classes,
            field_ok,
            col_ok,
        }
    }

    /// Consume a run of scalar fields, stopping at the first Python rule
    /// (true, field) or failed check (false, field). None means exhausted.
    fn next_extra<'py>(
        &self,
        fields: Bound<'py, PyIterator>,
        attrs: &Bound<'py, PyAny>,
        seen: &Bound<'py, PySet>,
        identity: &Bound<'py, PyAny>,
        columns: &Bound<'py, PyTuple>,
    ) -> PyResult<Option<(bool, Bound<'py, PyAny>)>> {
        let py = attrs.py();
        let dict = intern!(py, "__dict__");
        for item in fields {
            let field = item?;
            let cls = field.get_type();
            if !self.classes.iter().any(|c| cls.is(c.bind(py))) {
                return Ok(Some((true, field)));
            }
            let data = field.getattr(dict)?;
            let Ok(data) = data.cast_exact::<PyDict>() else {
                return Ok(Some((false, field)));
            };
            if !self.field_ok.bind(py).call1((data,))?.is_truthy()? {
                return Ok(Some((false, field)));
            }
            if let Some(col) = data.get_item(intern!(py, "cached_col"))?
                && !col.is_none()
            {
                // An unknown metaclass can implement equality. Only the
                // exact Django column classes have been checked.
                if !columns
                    .iter_borrowed()
                    .any(|known| col.is_exact_instance(&known))
                {
                    return Ok(Some((false, field)));
                }
                let state = col.getattr(dict)?;
                if !state.is_exact_instance_of::<PyDict>()
                    || !self.col_ok.bind(py).call1((state,))?.is_truthy()?
                {
                    return Ok(Some((false, field)));
                }
            }
            // Both attributes can be descriptors. Read them once, in the
            // same order as the Python loop, even on a mismatch.
            let expected = cls.getattr(intern!(py, "descriptor_class"))?;
            let name = field.getattr(intern!(py, "attname"))?;
            let descriptor = attrs.call_method1(intern!(py, "get"), (name,))?;
            if !descriptor.get_type().is(&expected) {
                return Ok(Some((false, field)));
            }
            seen.add(identity.call1((&field,))?)?;
        }
        Ok(None)
    }
}

/// Keep the registry dictionaries live. Django merges them on demand and
/// invalidates the merged dictionary when an application registers a lookup.
#[pyfunction]
fn _orm_registered<'py>(
    field: &Bound<'py, PyAny>,
    name: &Bound<'py, PyString>,
    registries: &Bound<'py, PyTuple>,
) -> PyResult<Option<Bound<'py, PyAny>>> {
    let py = field.py();
    let attrs = field.getattr(intern!(py, "__dict__"))?;
    let Ok(attrs) = attrs.cast_exact::<PyDict>() else {
        return Ok(None);
    };
    if let Some(instance) = attrs.get_item(intern!(py, "instance_lookups"))? {
        let Ok(instance) = instance.cast_exact::<PyDict>() else {
            return Ok(None);
        };
        if let Some(lookup) = instance.get_item(name)? {
            return Ok(Some(lookup));
        }
    }
    // A cache miss in Django must not read from an application mapping.
    let key = intern!(py, "class_lookups");
    for base in registries.iter_borrowed() {
        if base.contains(key)? {
            match base.get_item(key) {
                Ok(table) if table.is_exact_instance_of::<PyDict>() => {}
                Ok(_) => return Ok(None),
                Err(e) if e.is_instance_of::<PyKeyError>(py) => return Ok(None),
                Err(e) => return Err(e),
            }
        }
    }
    let merged = field
        .get_type()
        .call_method0(intern!(py, "get_class_lookups"))?;
    let Ok(merged) = merged.cast_exact::<PyDict>() else {
        return Ok(None);
    };
    merged.get_item(name)
}

type Target<'py> = (Bound<'py, PyAny>, Bound<'py, PyDict>);

/// Read only the instance dictionary, even when an application has
/// installed __getattribute__. Model metadata and FK targets stay live.
#[pyclass(frozen, name = "_OrmModelGuard", module = "django_bolt._core")]
struct ModelGuard {
    model_base: Py<PyType>,
    options_type: Py<PyType>,
    getattribute: Py<PyAny>,
    fields: Py<FieldGuard>,
    classes: Vec<Py<PyType>>,
    relations: Vec<(Py<PyType>, Py<PyType>)>,
}

impl ModelGuard {
    fn data<'py>(&self, obj: &Bound<'py, PyAny>) -> PyResult<Option<Bound<'py, PyDict>>> {
        let py = obj.py();
        Ok(self
            .getattribute
            .bind(py)
            .call1((obj, intern!(py, "__dict__")))?
            .cast_into_exact::<PyDict>()
            .ok())
    }
}

// Take a snapshot before comparing positions. Django can supply a mutable list.
fn snapshot(value: Bound<'_, PyAny>) -> Option<Bound<'_, PyTuple>> {
    if let Ok(list) = value.cast_exact::<PyList>() {
        Some(list.to_tuple())
    } else {
        value.cast_into_exact::<PyTuple>().ok()
    }
}

#[pymethods]
impl ModelGuard {
    #[new]
    fn new(
        model_base: Py<PyType>,
        options_type: Py<PyType>,
        getattribute: Py<PyAny>,
        fields: Py<FieldGuard>,
        classes: Vec<Py<PyType>>,
        relations: Vec<(Py<PyType>, Py<PyType>)>,
    ) -> Self {
        Self {
            model_base,
            options_type,
            getattribute,
            fields,
            classes,
            relations,
        }
    }

    fn options<'py>(&self, model: &Bound<'py, PyAny>) -> PyResult<Option<Bound<'py, PyDict>>> {
        let py = model.py();
        if !model.is_exact_instance(self.model_base.bind(py)) {
            return Ok(None);
        }
        // A descriptor at _meta must never bind during speculative planning.
        let attrs = model.getattr(intern!(py, "__dict__"))?;
        if !attrs.is_exact_instance_of::<PyMappingProxy>() {
            return Ok(None);
        }
        let opts = attrs.call_method1(intern!(py, "get"), (intern!(py, "_meta"),))?;
        if !opts.is_exact_instance(self.options_type.bind(py)) {
            return Ok(None);
        }
        let Some(data) = self.data(&opts)? else {
            return Ok(None);
        };
        let attrs = data.as_any();
        if !matches(&data, intern!(py, "model"), model)?
            || !attrs
                .get_item(intern!(py, "abstract"))?
                .is(PyBool::new(py, false))
            || !attrs
                .get_item(intern!(py, "parents"))?
                .cast_exact::<PyDict>()
                .is_ok_and(|v| v.is_empty())
            || !attrs
                .get_item(intern!(py, "proxy"))?
                .is(PyBool::new(py, false))
            || !attrs
                .get_item(intern!(py, "private_fields"))?
                .cast_exact::<PyList>()
                .is_ok_and(|v| v.is_empty())
            || !attrs
                .get_item(intern!(py, "order_with_respect_to"))?
                .is_none()
            || !attrs
                .get_item(intern!(py, "db_table"))?
                .is_exact_instance_of::<PyString>()
            || !attrs
                .get_item(intern!(py, "local_fields"))?
                .is_exact_instance_of::<PyList>()
        {
            return Ok(None);
        }
        let ordering = attrs.get_item(intern!(py, "ordering"))?;
        if !ordering.is_exact_instance_of::<PyTuple>() && !ordering.is_exact_instance_of::<PyList>()
        {
            return Ok(None);
        }
        Ok(Some(data))
    }

    /// Resolve a single scalar key without following joins or binding Django descriptors.
    fn target<'py>(&self, field: &Bound<'py, PyAny>) -> PyResult<Option<Target<'py>>> {
        let py = field.py();
        let Some((_, expected)) = self
            .relations
            .iter()
            .find(|(cls, _)| field.is_exact_instance(cls.bind(py)))
        else {
            return Ok(None);
        };
        let Some(data) = self.data(field)? else {
            return Ok(None);
        };
        let Some(rel) = data.get_item(intern!(py, "remote_field"))? else {
            return Ok(None);
        };
        if !rel.is_exact_instance(expected.bind(py)) {
            return Ok(None);
        }
        let Some(names) = data.get_item(intern!(py, "to_fields"))?.and_then(snapshot) else {
            return Ok(None);
        };
        if names.len() != 1 {
            return Ok(None);
        }
        let Some(attrs) = self.data(&rel)? else {
            return Ok(None);
        };
        let Some(model) = attrs.get_item(intern!(py, "model"))? else {
            return Ok(None);
        };
        let Some(opts) = self.options(&model)? else {
            return Ok(None);
        };
        let name = names.get_borrowed_item(0)?;
        if name.is_none() {
            let pk = opts.as_any().get_item(intern!(py, "pk"))?;
            return Ok(Some((pk, opts)));
        }
        if !name.is_exact_instance_of::<PyString>() {
            return Ok(None);
        }
        let local = opts.as_any().get_item(intern!(py, "local_fields"))?;
        let Ok(local) = local.cast_exact::<PyList>() else {
            return Ok(None);
        };
        for candidate in local.to_tuple().iter() {
            // Check class identity before looking inside a field. An unknown
            // metaclass can run arbitrary code in __hash__ or __eq__.
            let cls = candidate.get_type();
            if !self.classes.iter().any(|known| cls.is(known.bind(py))) {
                return Ok(None);
            }
            let Some(attrs) = self.data(&candidate)? else {
                return Ok(None);
            };
            if let Some(key) = attrs.get_item(intern!(py, "name"))?
                && key.is_exact_instance_of::<PyString>()
                && key.eq(name)?
            {
                return Ok(Some((candidate, opts)));
            }
        }
        Ok(None)
    }

    fn same_target(
        &self,
        field: &Bound<'_, PyAny>,
        target: &Bound<'_, PyAny>,
        cls: &Bound<'_, PyAny>,
    ) -> PyResult<bool> {
        let Some((live, opts)) = self.target(field)? else {
            return Ok(false);
        };
        let py = field.py();
        Ok(live.is(target)
            && self.fields.get().ordinary(
                target,
                cls,
                &opts.as_any().get_item(intern!(py, "db_table"))?,
                &opts.as_any().get_item(intern!(py, "model"))?,
                None,
            )?)
    }
}

// Some field types need Python checks in addition to the registry checks.
type FilterRule = (Py<Guard>, Py<PyTuple>, bool);

/// Check fields and lookup classes in one pass per table. A filter needs
/// only the columns it touches. A terminal must recheck the entire table.
#[pyclass(frozen, name = "_OrmSchemaGuard", module = "django_bolt._core")]
pub(super) struct SchemaGuard {
    model: Py<PyAny>,
    table: Py<PyAny>,
    pk: Py<PyAny>,
    ordering: Py<PyTuple>,
    columns: Py<PyTuple>,
    positions: ahash::AHashMap<usize, usize>,
    hooks: Py<Guard>,
    models: Py<ModelGuard>,
    filters: Vec<FilterRule>,
    lookups: Py<PyDict>,
}

#[pymethods]
impl SchemaGuard {
    #[new]
    fn new(
        model: Py<PyAny>,
        layout: (Py<PyAny>, Py<PyAny>, Py<PyTuple>),
        columns: &Bound<'_, PyTuple>,
        hooks: Py<Guard>,
        models: Py<ModelGuard>,
        filters: Vec<FilterRule>,
        lookups: Py<PyDict>,
    ) -> PyResult<Self> {
        let (table, pk, ordering) = layout;
        let mut positions = ahash::AHashMap::with_capacity(columns.len());
        for (index, row) in columns.iter_borrowed().enumerate() {
            let column = row.cast_exact::<PyTuple>()?;
            let field = column.get_borrowed_item(0)?;
            positions.insert(field.as_ptr() as usize, index);
        }
        Ok(Self {
            model,
            table,
            pk,
            ordering,
            columns: columns.clone().unbind(),
            positions,
            hooks,
            models,
            filters,
            lookups,
        })
    }

    /// Read the resolved filter of an aggregate. None leaves it to Django.
    #[pyo3(name = "aggregate_filter", signature = (q_cls, node, classes, targets, joins=None, alias_of=None))]
    fn read_aggregate_filter<'py>(
        &self,
        q_cls: &Bound<'py, PyType>,
        node: &Bound<'py, PyAny>,
        classes: &Bound<'py, PyDict>,
        targets: &Bound<'py, PyDict>,
        joins: Option<&Bound<'py, PyDict>>,
        alias_of: Option<&Bound<'py, PyAny>>,
    ) -> PyResult<Option<Bound<'py, PyAny>>> {
        self.aggregate_filter(q_cls, node, classes, targets, joins, alias_of)
    }

    /// The immutable columns hold each field for the lifetime of this index.
    fn position(&self, field: &Bound<'_, PyAny>) -> Option<usize> {
        self.positions.get(&(field.as_ptr() as usize)).copied()
    }

    /// Query.names_to_path() uses the live mapping, including "pk" resolved
    /// to its concrete name. Never initialize Django's cached property here.
    fn resolves_fields(&self, options: &Bound<'_, PyDict>) -> PyResult<bool> {
        let py = options.py();
        let Some(mapping) = options.get_item(intern!(py, "_forward_fields_map"))? else {
            return Ok(true);
        };
        let Ok(fields) = mapping.cast_exact::<PyDict>() else {
            return Ok(false);
        };
        with_critical_section(fields, || {
            // A custom key with the same hash can run application __eq__ in
            // a speculative lookup. Check every key before looking up a name.
            if fields
                .iter()
                .any(|(key, _)| !key.is_exact_instance_of::<PyString>())
            {
                return Ok(false);
            }
            for row in self.columns.bind(py).iter_borrowed() {
                let row = row.cast::<PyTuple>()?;
                let field = row.get_borrowed_item(0)?;
                let names = row.get_borrowed_item(2)?.cast::<PyTuple>()?;
                let name = names.get_borrowed_item(0)?.cast_exact::<PyString>()?;
                let attname = names.get_borrowed_item(1)?.cast_exact::<PyString>()?;
                if !matches(fields, &name, &field)?
                    || (!name.is(attname) && !matches(fields, &attname, &field)?)
                {
                    return Ok(false);
                }
            }
            Ok(true)
        })
    }

    #[pyo3(signature = (keys, project=None))]
    fn accepts(
        &self,
        keys: &Bound<'_, PyAny>,
        project: Option<&Bound<'_, PyAny>>,
    ) -> PyResult<Option<bool>> {
        let py = keys.py();
        let models = self.models.get();
        let model = self.model.bind(py);
        let Some(opts) = models.options(model)? else {
            return Ok(Some(false));
        };
        if !matches(&opts, intern!(py, "db_table"), self.table.bind(py))?
            || !matches(&opts, intern!(py, "pk"), self.pk.bind(py))?
        {
            return Ok(Some(false));
        }
        let Some(order) = opts.get_item(intern!(py, "ordering"))?.and_then(snapshot) else {
            return Ok(Some(false));
        };
        let expected = self.ordering.bind(py);
        if order.len() != expected.len() {
            return Ok(Some(false));
        }
        let local = opts.as_any().get_item(intern!(py, "local_fields"))?;
        let Ok(local) = local.cast_exact::<PyList>() else {
            return Ok(Some(false));
        };
        let mut fields = local.to_tuple();
        if let Some(project) = project {
            // Sparse layouts still use Python's custom scalar eligibility rules.
            fields = project.call1((fields,))?.cast_into_exact::<PyTuple>()?;
        }
        if !order
            .iter_borrowed()
            .zip(expected.iter_borrowed())
            .all(|(a, b)| a.is(b))
            || !self.hooks.get().unchanged(py)?
            || !models.fields.get().unchanged(
                &fields,
                self.columns.bind(py),
                self.table.bind(py),
                model,
            )?
        {
            return Ok(Some(false));
        }
        self.check(keys, false)
    }

    fn can_filter(&self, keys: &Bound<'_, PyAny>) -> PyResult<Option<bool>> {
        self.check(keys, true)
    }
}

impl SchemaGuard {
    // None requests the remaining Python checks. Keep walking the entire
    // batch so a later invalid lookup still rejects the operation.
    fn check(&self, keys: &Bound<'_, PyAny>, filter: bool) -> PyResult<Option<bool>> {
        let py = keys.py();
        let columns = self.columns.bind(py);
        let mut extra = false;
        let mut last: Option<(usize, Bound<'_, PyString>)> = None;
        for key in keys.try_iter()? {
            let key = key?;
            let key = key.cast_exact::<PyTuple>()?;
            let index = key.get_borrowed_item(0)?.extract::<usize>()?;
            let name = key.get_borrowed_item(1)?.cast_exact::<PyString>()?;
            let same = last.as_ref().is_some_and(|(i, _)| *i == index);
            if let Some((_, previous)) = &last
                && same
                && name.as_any().eq(previous)?
            {
                continue;
            }
            let Some((hooks, registries, needs_extra)) = self.filters.get(index) else {
                return Ok(Some(false));
            };
            extra |= *needs_extra;
            let row = columns.get_borrowed_item(index)?.cast::<PyTuple>()?;
            let field = row.get_borrowed_item(0)?;
            if filter && !same {
                let cls = row.get_borrowed_item(1)?;
                let column = row.get_borrowed_item(2)?.cast::<PyTuple>()?;
                if !hooks.get().unchanged(py)?
                    || !self.models.get().fields.get().ordinary(
                        &field,
                        &cls,
                        self.table.bind(py),
                        self.model.bind(py),
                        Some(&column),
                    )?
                {
                    return Ok(Some(false));
                }
            }
            let allowed = row.get_borrowed_item(3)?.cast_exact::<PyDict>()?;
            let Some(expected) = allowed.get_item(name)? else {
                return Ok(Some(false));
            };
            let Some(guard) = self.lookups.bind(py).get_item(&expected)? else {
                return Ok(Some(false));
            };
            if guard.is_none()
                || !_orm_registered(&field, &name, registries.bind(py))?
                    .is_some_and(|actual| actual.is(&expected))
                || !guard.cast::<Guard>()?.get().unchanged(py)?
            {
                return Ok(Some(false));
            }
            last = Some((index, name.to_owned()));
        }
        Ok((!extra).then_some(true))
    }
}

/// Match classes by identity. Looking up an unknown type as a dictionary
/// key can invoke a custom metaclass's hash or comparison method.
type FieldRule = (Py<PyType>, Py<PyType>, Option<Py<Guard>>, bool);

#[pyclass(frozen, name = "_OrmRowGuard", module = "django_bolt._core")]
struct RowGuard {
    rules: Vec<FieldRule>,
    model_hooks: Vec<Py<PyString>>,
    model: Py<Guard>,
    scalar_descriptor: Py<PyType>,
}

#[pymethods]
impl RowGuard {
    #[new]
    fn new(
        rules: Vec<FieldRule>,
        model_hooks: Vec<Py<PyString>>,
        model: Py<Guard>,
        scalar_descriptor: Py<PyType>,
    ) -> Self {
        Self {
            rules,
            model_hooks,
            model,
            scalar_descriptor,
        }
    }

    /// Django can replace a field or its descriptor while a query is in flight.
    /// Return None for a hook. True permits attribute assignment without a setter.
    fn assignment(
        &self,
        attrs: &Bound<'_, PyMappingProxy>,
        fields: &Bound<'_, PyTuple>,
        names: &Bound<'_, PyTuple>,
    ) -> PyResult<Option<bool>> {
        if fields.len() != names.len() {
            return Ok(None);
        }
        let py = attrs.py();
        if !self.model.get().unchanged(py)? {
            return Ok(None);
        }
        for name in &self.model_hooks {
            if attrs.contains(name.bind(py))? {
                return Ok(None);
            }
        }
        let mut checked = None;
        let mut scalar = true;
        for (field, name) in fields.iter_borrowed().zip(names.iter_borrowed()) {
            let cls = field.get_type();
            let Some((_, expected, hooks, relation)) =
                self.rules.iter().find(|(kind, ..)| cls.is(kind.bind(py)))
            else {
                return Ok(None);
            };
            scalar &= expected.as_ptr() == self.scalar_descriptor.as_ptr();
            if let Some(guard) = hooks {
                if checked != Some(guard.as_ptr()) && !guard.get().unchanged(py)? {
                    return Ok(None);
                }
                checked = Some(guard.as_ptr());
            }
            if !name.is_exact_instance_of::<PyString>() {
                return Ok(None);
            }
            let descriptor = match attrs.get_item(name) {
                Ok(d) if d.is_exact_instance(expected.bind(py)) => d,
                Ok(_) => return Ok(None),
                Err(e) if e.is_instance_of::<PyKeyError>(py) => return Ok(None),
                Err(e) => return Err(e),
            };
            if !descriptor
                .getattr_opt(intern!(py, "field"))?
                .is_some_and(|f| f.is(field))
            {
                return Ok(None);
            }
            let data = field.getattr(intern!(py, "__dict__"))?;
            let Ok(data) = data.cast_exact::<PyDict>() else {
                return Ok(None);
            };
            if *relation && data.contains(intern!(py, "is_cached"))? {
                return Ok(None);
            }
            let Some(attname) = data.get_item(intern!(py, "attname"))? else {
                return Ok(None);
            };
            if !attname.is(name)
                && (!attname.is_exact_instance_of::<PyString>() || !attname.eq(name)?)
            {
                return Ok(None);
            }
        }
        Ok(Some(scalar))
    }
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    #[cfg(not(Py_GIL_DISABLED))]
    m.add_function(wrap_pyfunction!(watch::_orm_watch_classes, m)?)?;
    m.add_function(wrap_pyfunction!(_orm_registered, m)?)?;
    m.add_class::<reuse::Reuse>()?;
    m.add_class::<tree::TreeGuard>()?;
    m.add_class::<ModelGuard>()?;
    m.add_class::<SchemaGuard>()?;
    m.add_class::<Guard>()?;
    m.add_class::<RowGuard>()?;
    m.add_class::<ScalarFields>()?;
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
guard = _OrmRowGuard(((Field, Descriptor, hooks, True),), ("from_db",), _OrmGuard(()), object)
args = (vars(Model), (field,), ("key",))
assert guard.assignment(*args) is False
plain = _OrmRowGuard(((Field, Descriptor, hooks, False),), ("from_db",), _OrmGuard(()), Descriptor)
assert plain.assignment(*args) is True
Model.from_db = Surprise()
assert guard.assignment(*args) is None
del Model.from_db
assert guard.assignment(*args) is False
assert guard.assignment(vars(Model), (), ("key",)) is None
assert guard.assignment(vars(Model), (field,), (Surprise(),)) is None
field.is_cached = object()
assert guard.assignment(*args) is None
del field.is_cached
Descriptor.__set__ = object()
assert guard.assignment(*args) is None
del Descriptor.__set__
field.attname = Surprise()
assert guard.assignment(*args) is None
field.attname = "key"
assert guard.assignment(*args) is False
Model.key = Descriptor()
assert guard.assignment(*args) is None
del Model.key
assert guard.assignment(*args) is None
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

bridge = Hook()
wrapped = Guard(((vars(Field), frozenset(), (("get_col", original),)),), replacement=(original, bridge))
assert wrapped.unchanged()
Field.get_col = bridge
assert wrapped.unchanged() and not guard.unchanged()
Field.get_col = Hook()
assert not wrapped.unchanged()
Field.get_col = original
assert wrapped.unchanged()
"#,
                Some(&globals),
                None,
            )
        })
    }
}
