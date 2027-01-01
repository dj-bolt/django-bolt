//! Consume the ordinary part of a Query's expression graph in one crossing.
//! Never invoke a protocol on an unknown object, including its metaclass.
//! The caller still checks fields, relations, references and nested queries.

use super::Guard;
use ahash::{AHashMap, AHashSet};
use pyo3::intern;
use pyo3::prelude::*;
use pyo3::sync::critical_section::with_critical_section;
use pyo3::types::{PyDict, PyFrozenSet, PyList, PySet, PyString, PyTuple, PyType};

// Holding each class makes the address key valid for the guard's lifetime.
type Rule = (Py<PyType>, Option<Py<Guard>>, bool);

#[pyclass(frozen, name = "_OrmTreeGuard", module = "django_bolt._core")]
pub(super) struct TreeGuard {
    rules: AHashMap<usize, Rule>,
    column: Py<PyType>,
    hooks: Py<PyFrozenSet>,
    column_pairs: Py<PyType>,
    join: Py<PyType>,
    join_fields: Vec<Py<PyType>>,
}

#[pymethods]
impl TreeGuard {
    #[new]
    #[pyo3(signature = (scalars, nodes, column, hooks, *, column_pairs, join, join_fields))]
    fn new(
        scalars: Vec<Py<PyType>>,
        nodes: Vec<(Py<PyType>, Py<Guard>, bool)>,
        column: Py<PyType>,
        hooks: Py<PyFrozenSet>,
        column_pairs: Py<PyType>,
        join: Py<PyType>,
        join_fields: Vec<Py<PyType>>,
    ) -> Self {
        let mut rules = AHashMap::with_capacity(scalars.len() + nodes.len());
        for class in scalars {
            rules.insert(class.as_ptr() as usize, (class, None, false));
        }
        for (class, guard, function) in nodes {
            rules.insert(class.as_ptr() as usize, (class, Some(guard), function));
        }
        Self {
            rules,
            column,
            hooks,
            column_pairs,
            join,
            join_fields,
        }
    }

    /// Replace the newly queued arguments with just those requiring a
    /// specialized rule. Keep the traversal order of the Python stack.
    fn compact<'py>(
        &self,
        pending: &Bound<'py, PyList>,
        start: usize,
        checked: &Bound<'py, PySet>,
        converter_ok: &Bound<'py, PyAny>,
    ) -> PyResult<bool> {
        let py = pending.py();
        let end = pending.len();
        let mut stack = Vec::with_capacity(end.saturating_sub(start));
        for i in start..end {
            stack.push(pending.get_item(i)?);
        }
        let mut remaining = Vec::new();
        let mut visited = AHashSet::new();
        while let Some(value) = stack.pop() {
            let kind = value.get_type_ptr() as usize;
            if let Some((class, guard, function)) = self.rules.get(&kind) {
                let Some(guard) = guard else {
                    // An exact scalar never needs inspection.
                    continue;
                };
                if !visited.insert(value.as_ptr() as usize) {
                    continue;
                }
                if !checked.contains(class.bind(py))? {
                    if !guard.get().unchanged(py)? {
                        return Ok(false);
                    }
                    checked.add(class.bind(py))?;
                }
                let data = value.getattr(intern!(py, "__dict__"))?;
                let Ok(data) = data.cast_exact::<PyDict>() else {
                    return Ok(false);
                };
                let before = stack.len();
                if !self.children(data, class, *function, &mut stack, converter_ok)? {
                    // A converter, relation or transform needs Python's
                    // complete rule for this node, including all its children.
                    stack.truncate(before);
                    remaining.push(value);
                }
            } else if let Ok(items) = value.cast_exact::<PyTuple>() {
                if !items.is_empty() && visited.insert(value.as_ptr() as usize) {
                    stack.extend(items.iter());
                }
            } else if let Ok(items) = value.cast_exact::<PyList>() {
                if !items.is_empty() && visited.insert(value.as_ptr() as usize) {
                    with_critical_section(items, || stack.extend(items.iter()));
                }
            } else if let Ok(items) = value.cast_exact::<PySet>() {
                if !items.is_empty() && visited.insert(value.as_ptr() as usize) {
                    with_critical_section(items, || stack.extend(items.iter()));
                }
            } else if let Ok(items) = value.cast_exact::<PyFrozenSet>() {
                if !items.is_empty() && visited.insert(value.as_ptr() as usize) {
                    stack.extend(items.iter());
                }
            } else if let Ok(items) = value.cast_exact::<PyDict>() {
                if !items.is_empty() && visited.insert(value.as_ptr() as usize) {
                    with_critical_section(items, || {
                        stack.extend(items.iter().map(|(k, _)| k));
                        stack.extend(items.iter().map(|(_, v)| v));
                    });
                }
            } else {
                remaining.push(value);
            }
        }
        if remaining.is_empty() {
            pending.del_slice(start, end)?;
        } else {
            remaining.reverse();
            pending.set_slice(start, end, PyList::new(py, remaining)?.as_any())?;
        }
        Ok(true)
    }
}

impl TreeGuard {
    fn children<'py>(
        &self,
        data: &Bound<'py, PyDict>,
        class: &Py<PyType>,
        function: bool,
        stack: &mut Vec<Bound<'py, PyAny>>,
        converter_ok: &Bound<'py, PyAny>,
    ) -> PyResult<bool> {
        let py = data.py();
        let column = class.is(&self.column);
        let join = class.is(&self.join);
        let mut target = None;
        let mut output = None;
        let mut plain_function = !function;
        let mut converter = None;
        let ordinary = with_critical_section(data, || -> PyResult<bool> {
            for (name, item) in data.iter() {
                let Ok(name) = name.cast_exact::<PyString>() else {
                    return Ok(false);
                };
                if self.hooks.bind(py).contains(name)? {
                    return Ok(false);
                }
                match name.to_str() {
                    // Python's _join_parts() inspects all attributes and
                    // authorizes generic relations separately. Keep that
                    // policy for unusual joins and nonstandard fields.
                    Ok("_constructor_args" | "identity") if join => return Ok(false),
                    Ok("_constructor_args" | "identity") => continue,
                    Ok("join_field")
                        if join
                            && !self
                                .join_fields
                                .iter()
                                .any(|field| item.is_exact_instance(field.bind(py))) =>
                    {
                        return Ok(false);
                    }
                    // Related lookups on ColPairs can carry model instances.
                    // Python verifies their loaded keys without reading descriptors.
                    Ok("lhs") if item.is_exact_instance(self.column_pairs.bind(py)) => {
                        return Ok(false);
                    }
                    // Django caches conversion on shared annotations after the
                    // first evaluation. Validate the cached function itself
                    // without sending its entire expression back to Python.
                    // Join uses _join_parts() and has no converter exception.
                    Ok("convert_value") if !join => {
                        converter = Some(item);
                        continue;
                    }
                    Ok("convert_value") | Err(_) => return Ok(false),
                    Ok("bilateral_transforms")
                        if !item.cast_exact::<PyList>().is_ok_and(|v| v.is_empty()) =>
                    {
                        return Ok(false);
                    }
                    // Let ordinary_instance() verify nonempty options, instance
                    // templates and custom renderers using the original node.
                    Ok("function" | "template" | "arg_joiner" | "filter_template") if function => {
                        return Ok(false);
                    }
                    Ok("extra") if function => {
                        plain_function = item.cast_exact::<PyDict>().is_ok_and(|d| d.is_empty());
                        continue;
                    }
                    Ok("target") if column => target = Some(item.as_ptr()),
                    Ok("output_field") if column => {
                        // The normal Col stores the same field twice. If they
                        // differ, defer the entire node to the Python walk.
                        output = Some(item.as_ptr());
                        continue;
                    }
                    _ => {}
                }
                stack.push(item);
            }
            Ok(plain_function && (!column || target == output))
        })?;
        // Never call Python while iterating an instance dictionary.
        if ordinary && let Some(value) = converter {
            return converter_ok.call1((value,))?.is_truthy();
        }
        Ok(ordinary)
    }
}
