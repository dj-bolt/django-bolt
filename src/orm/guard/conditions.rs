//! Read already-resolved predicates for one operation on a shared QuerySet.
//! No references to the parent lookup objects survive this call.

use super::{Guard, SchemaGuard, matches};
use pyo3::intern;
use pyo3::prelude::*;
use pyo3::sync::critical_section::with_critical_section;
use pyo3::types::{PyBool, PyDict, PyFloat, PyInt, PyList, PyString, PyTuple, PyType};

fn primitive(value: &Bound<'_, PyAny>) -> bool {
    value.is_exact_instance_of::<PyInt>()
        || value.is_exact_instance_of::<PyString>()
        || value.is_exact_instance_of::<PyBool>()
        || value.is_exact_instance_of::<PyFloat>()
}

fn operands<'py>(attrs: &Bound<'py, PyDict>) -> Option<(Bound<'py, PyAny>, Bound<'py, PyAny>)> {
    // Check each key before hashing anything. In particular, no descriptor or
    // user-defined equality method may run during speculative compilation.
    with_critical_section(attrs, || {
        let mut left = None;
        let mut right = None;
        let mut direct = false;
        for (name, value) in attrs.iter() {
            match name.cast_exact::<PyString>().ok()?.to_str().ok()? {
                "lhs" => left = Some(value),
                "rhs" => right = Some(value),
                "bilateral_transforms" => direct = value.cast_exact::<PyList>().ok()?.is_empty(),
                "contains_aggregate" | "contains_over_clause"
                    if value.is(PyBool::new(attrs.py(), false)) => {}
                "_constructor_args" => {}
                _ => return None,
            }
        }
        direct.then_some((left?, right?))
    })
}

fn literal<'py>(name: &str, rhs: Bound<'py, PyAny>) -> Option<Bound<'py, PyAny>> {
    if !matches!(name, "in" | "range") {
        return primitive(&rhs).then_some(rhs);
    }
    let values = if let Ok(items) = rhs.cast_exact::<PyList>() {
        items.to_tuple()
    } else {
        rhs.cast_into_exact::<PyTuple>().ok()?
    };
    if values.iter_borrowed().all(|v| v.is_none() || primitive(&v)) {
        Some(values.into_any())
    } else {
        None
    }
}

/// A concrete Col belongs to the table which supplied its cached field.
/// Read its dictionary without hashing arbitrary application keys.
fn column<'py>(attrs: &Bound<'py, PyDict>) -> Option<(Bound<'py, PyString>, Bound<'py, PyAny>)> {
    with_critical_section(attrs, || {
        let mut field = None;
        let mut alias = None;
        let mut output = None;
        for (name, value) in attrs.iter() {
            match name.cast_exact::<PyString>().ok()?.to_str().ok()? {
                "alias" => alias = value.cast_into_exact::<PyString>().ok(),
                "target" => field = Some(value),
                "output_field" => output = Some(value),
                "contains_aggregate" | "contains_over_clause"
                    if !value.is(PyBool::new(attrs.py(), false)) =>
                {
                    return None;
                }
                _ => {}
            }
        }
        let field = field?;
        output?.is(&field).then_some((alias?, field))
    })
}

impl SchemaGuard {
    pub(in crate::orm) fn conditions<'py>(
        &self,
        children: &Bound<'py, PyList>,
        classes: &Bound<'py, PyDict>,
        targets: &Bound<'py, PyDict>,
        joins: Option<&Bound<'py, PyDict>>,
    ) -> PyResult<Option<Bound<'py, PyTuple>>> {
        let py = children.py();
        let dict = intern!(py, "__dict__");
        let col_type = self.models.get().fields.get().col.bind(py);
        let children = children.to_tuple();
        let mut pairs = Vec::with_capacity(children.len());
        for child in children.iter_borrowed() {
            let class = child.get_type();
            if !class.is_exact_instance_of::<PyType>() {
                return Ok(None);
            }
            let Some(rule) = classes.get_item(&class)? else {
                return Ok(None);
            };
            let rule = rule.cast_exact::<PyTuple>()?;
            let name = rule.get_borrowed_item(0)?.cast::<PyString>()?;
            let Ok(guard) = rule.get_borrowed_item(1)?.cast::<Guard>() else {
                return Ok(None);
            };
            if !guard.get().unchanged(py)? {
                return Ok(None);
            }
            let Some((left, rhs)) = child
                .getattr(dict)?
                .cast_exact::<PyDict>()
                .ok()
                .and_then(operands)
            else {
                return Ok(None);
            };
            if !left.is_exact_instance(col_type) {
                return Ok(None);
            }
            let attrs = left.getattr(dict)?;
            let Ok(attrs) = attrs.cast_exact::<PyDict>() else {
                return Ok(None);
            };
            let Some((alias, field)) = column(attrs) else {
                return Ok(None);
            };
            // Alias bindings come only from the checked graph for this read.
            // A name shared by two tables must use the lookup rules, column
            // index and FK targets of the exact table Django resolved.
            let binding;
            let path;
            let (guard, prefix, targets) = if alias.is(self.table.bind(py)) {
                (self, "", targets.as_borrowed())
            } else {
                let Some(joins) = joins else { return Ok(None) };
                let Some(info) = joins.get_item(&alias)? else {
                    return Ok(None);
                };
                binding = info.cast_into_exact::<PyTuple>()?;
                let guard = binding.get_borrowed_item(1)?.cast::<SchemaGuard>()?.get();
                if !alias.is(guard.table.bind(py)) {
                    return Ok(None);
                }
                path = binding.get_borrowed_item(0)?.cast_exact::<PyString>()?;
                (
                    guard,
                    path.to_str()?,
                    binding.get_borrowed_item(2)?.cast_exact::<PyDict>()?,
                )
            };
            let Some(i) = guard.position(&field) else {
                return Ok(None);
            };
            let row = guard
                .columns
                .bind(py)
                .get_borrowed_item(i)?
                .cast_exact::<PyTuple>()?;
            let allowed = row.get_borrowed_item(3)?.cast_exact::<PyDict>()?;
            if !matches(&allowed, &name, &class)? {
                return Ok(None);
            }
            let attrs = field.getattr(dict)?;
            let Ok(attrs) = attrs.cast_exact::<PyDict>() else {
                return Ok(None);
            };
            if !matches(attrs, intern!(py, "cached_col"), &left)? {
                return Ok(None);
            }
            if let Some(rel) = targets.get_item(i)? {
                let Some(related) = attrs.get_item(intern!(py, "foreign_related_fields"))? else {
                    return Ok(None);
                };
                let Ok(related) = related.cast_exact::<PyTuple>() else {
                    return Ok(None);
                };
                if related.len() != 1
                    || !related
                        .get_borrowed_item(0)?
                        .is(rel.cast::<PyTuple>()?.get_borrowed_item(1)?)
                {
                    return Ok(None);
                }
            }
            let op = name.to_str()?;
            let Some(value) = literal(op, rhs) else {
                return Ok(None);
            };
            let column = row.get_borrowed_item(2)?.cast_exact::<PyTuple>()?;
            let key = column.get_borrowed_item(1)?.cast_exact::<PyString>()?;
            let key = key.to_str()?;
            pairs.push((format!("{prefix}{key}__{op}"), value));
        }
        // Positional pairs keep the order, even for repeated tests of the same column.
        Ok(Some(PyTuple::new(py, pairs)?))
    }
}
