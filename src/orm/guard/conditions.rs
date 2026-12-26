//! Read already-resolved predicates for one operation on a shared QuerySet.
//! No references to the parent lookup objects survive this call.

use super::super::operand::Snapshot;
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

/// The two sides of a lookup, and whether Django found an aggregate in it.
type Sides<'py> = (Bound<'py, PyAny>, Bound<'py, PyAny>, bool);

fn operands<'py>(attrs: &Bound<'py, PyDict>) -> Option<Sides<'py>> {
    // Check each key before hashing anything. In particular, no descriptor or
    // user-defined equality method may run during speculative compilation.
    with_critical_section(attrs, || {
        let mut left = None;
        let mut right = None;
        let mut direct = false;
        let mut aggregate = false;
        for (name, value) in attrs.iter() {
            match name.cast_exact::<PyString>().ok()?.to_str().ok()? {
                "lhs" => left = Some(value),
                "rhs" => right = Some(value),
                "bilateral_transforms" => direct = value.cast_exact::<PyList>().ok()?.is_empty(),
                "contains_aggregate" => aggregate = value.cast_exact::<PyBool>().ok()?.is_true(),
                "contains_over_clause" if value.is(PyBool::new(attrs.py(), false)) => {}
                "_constructor_args" => {}
                _ => return None,
            }
        }
        direct.then_some((left?, right?, aggregate))
    })
}

/// A number, a string or a boolean has one meaning for each of these lookups.
/// The caller checks the items of a list.
fn annotated_value(name: &str, rhs: &Bound<'_, PyAny>) -> bool {
    let text = rhs.is_exact_instance_of::<PyString>();
    let number = rhs.is_exact_instance_of::<PyInt>() || rhs.is_exact_instance_of::<PyFloat>();
    let flag = rhs.is_exact_instance_of::<PyBool>();
    match name {
        "exact" => number || text || flag,
        "gt" | "gte" | "lt" | "lte" => number || text,
        "iexact" | "contains" | "icontains" | "startswith" | "istartswith" | "endswith"
        | "iendswith" => text,
        "isnull" => flag,
        "in" | "range" => true,
        _ => false,
    }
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

type Column<'py> = (Bound<'py, PyString>, Bound<'py, PyAny>, Bound<'py, PyAny>);

/// Read the alias, target and output field of a concrete Col.
/// Read its dictionary without hashing arbitrary application keys.
fn reference<'py>(attrs: &Bound<'py, PyDict>) -> Option<Column<'py>> {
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
        Some((alias?, field?, output?))
    })
}

/// A concrete Col belongs to the table which supplied its cached field.
fn column<'py>(attrs: &Bound<'py, PyDict>) -> Option<(Bound<'py, PyString>, Bound<'py, PyAny>)> {
    let (alias, field, output) = reference(attrs)?;
    output.is(&field).then_some((alias, field))
}

/// Tell if a column has only the state that Django gives to a resolved copy.
fn copied(attrs: &Bound<'_, PyDict>) -> bool {
    with_critical_section(attrs, || {
        attrs.iter().all(|(name, value)| {
            let Ok(name) = name.cast_exact::<PyString>() else {
                return false;
            };
            match name.to_str() {
                Ok("alias" | "target" | "output_field" | "_constructor_args" | "identity") => true,
                Ok(
                    "is_summary"
                    | "contains_aggregate"
                    | "contains_over_clause"
                    | "contains_subquery"
                    | "possibly_multivalued",
                ) => value.is(PyBool::new(attrs.py(), false)),
                _ => false,
            }
        })
    })
}

/// The live lookup rules and targets of one read.
struct Context<'a, 'py> {
    q_cls: &'a Bound<'py, PyType>,
    classes: &'a Bound<'py, PyDict>,
    targets: &'a Bound<'py, PyDict>,
    joins: Option<&'a Bound<'py, PyDict>>,
    annotations: Option<&'a Bound<'py, PyDict>>,
    /// Name the annotation that a WHEN tests. Django can put a copy of it in the condition.
    alias_of: Option<&'a Bound<'py, PyAny>>,
    /// Read a subquery, or an operand of a subquery. None rejects the query.
    nested: Option<&'a Bound<'py, PyAny>>,
    /// The columns have the aliases of a subquery. ``joins`` has all tables.
    scoped: bool,
    /// Django replaces the column of a condition when it resolves an annotation again.
    copies: bool,
}

impl<'py> Context<'_, 'py> {
    fn read(
        &self,
        node: &Bound<'py, PyAny>,
        lookup: &str,
        negated: bool,
    ) -> PyResult<Option<Bound<'py, PyAny>>> {
        let Some(nested) = self.nested else {
            return Ok(None);
        };
        let value = nested.call1((node, lookup, negated))?;
        Ok((!value.is_none()).then_some(value))
    }
}

/// Django makes a new Col for each alias. Accept only the attributes it sets.
fn plain(attrs: &Bound<'_, PyDict>) -> bool {
    with_critical_section(attrs, || {
        attrs.iter().all(|(name, _)| {
            name.cast_exact::<PyString>().is_ok_and(|name| {
                matches!(
                    name.to_str(),
                    Ok("alias"
                        | "target"
                        | "output_field"
                        | "identity"
                        | "_constructor_args"
                        | "contains_aggregate"
                        | "contains_over_clause"
                        | "contains_subquery"
                        | "possibly_multivalued"
                        | "is_summary")
                )
            })
        })
    })
}

impl SchemaGuard {
    #[allow(clippy::too_many_arguments)] // The live state of one query.
    pub(in crate::orm) fn conditions<'py>(
        &self,
        q_cls: &Bound<'py, PyType>,
        children: &Bound<'py, PyList>,
        classes: &Bound<'py, PyDict>,
        targets: &Bound<'py, PyDict>,
        joins: Option<&Bound<'py, PyDict>>,
        annotations: Option<&Bound<'py, PyDict>>,
        nested: Option<&Bound<'py, PyAny>>,
        scoped: bool,
    ) -> PyResult<Option<Bound<'py, PyTuple>>> {
        let context = Context {
            q_cls,
            classes,
            targets,
            joins,
            annotations,
            alias_of: None,
            nested,
            scoped,
            copies: false,
        };
        self.group(children, &context, false, 0)
    }

    /// Build the Q of an aggregate's own filter or of a WHEN. Without `joins`
    /// it can use only the base table. Only a WHEN can test an annotation.
    pub(in crate::orm) fn aggregate_filter<'py>(
        &self,
        q_cls: &Bound<'py, PyType>,
        node: &Bound<'py, PyAny>,
        classes: &Bound<'py, PyDict>,
        targets: &Bound<'py, PyDict>,
        joins: Option<&Bound<'py, PyDict>>,
        alias_of: Option<&Bound<'py, PyAny>>,
    ) -> PyResult<Option<Bound<'py, PyAny>>> {
        let context = Context {
            q_cls,
            classes,
            targets,
            joins,
            annotations: None,
            alias_of,
            nested: None,
            scoped: false,
            copies: true,
        };
        self.nested(node, &context, false, 0)
    }

    /// Describe an F() operand on the same table as the column it compares.
    fn operand<'py>(
        &self,
        rhs: &Bound<'py, PyAny>,
        alias: &Bound<'py, PyString>,
        prefix: &str,
        targets: &Bound<'py, PyDict>,
        negated: bool,
    ) -> PyResult<Option<Bound<'py, PyAny>>> {
        let py = rhs.py();
        let attrs = rhs.getattr(intern!(py, "__dict__"))?;
        let Ok(attrs) = attrs.cast_exact::<PyDict>() else {
            return Ok(None);
        };
        let Some((source, field, output)) = reference(attrs) else {
            return Ok(None);
        };
        let Some(i) = self.position(&field) else {
            return Ok(None);
        };
        // ForeignKey.get_col() gives the related field to its Col.
        let expected = match targets.get_item(i)? {
            Some(rel) => rel.cast::<PyTuple>()?.get_item(1)?,
            None => field,
        };
        if !source.is(alias) || !output.is(&expected) {
            return Ok(None);
        }
        let row = self
            .columns
            .bind(py)
            .get_borrowed_item(i)?
            .cast_exact::<PyTuple>()?;
        let column = row.get_borrowed_item(2)?.cast_exact::<PyTuple>()?;
        let key = column.get_borrowed_item(1)?.cast_exact::<PyString>()?;
        let key = key.to_str()?;
        // A nullable operand adds its own test below a negated group.
        if negated && column.get_borrowed_item(4)?.is_truthy()? {
            return Ok(None);
        }
        let tree = ("F", format!("{prefix}{key}")).into_pyobject(py)?;
        Ok(Some(
            Bound::new(
                py,
                Snapshot {
                    tree: tree.unbind(),
                },
            )?
            .into_any(),
        ))
    }

    fn group<'py>(
        &self,
        children: &Bound<'py, PyList>,
        context: &Context<'_, 'py>,
        negated: bool,
        depth: usize,
    ) -> PyResult<Option<Bound<'py, PyTuple>>> {
        let children = children.to_tuple();
        let mut pairs = Vec::with_capacity(children.len());
        for child in children.iter_borrowed() {
            let Some(pair) = self.condition(&child, context, negated, depth)? else {
                return Ok(None);
            };
            pairs.push(pair);
        }
        // Positional pairs keep the order, even for repeated tests of the same column.
        Ok(Some(PyTuple::new(children.py(), pairs)?))
    }

    /// Build the Q for a nested WhereNode. The caller compares the type of
    /// each join with the live query, because OR and NOT can change it.
    fn nested<'py>(
        &self,
        node: &Bound<'py, PyAny>,
        context: &Context<'_, 'py>,
        negated: bool,
        depth: usize,
    ) -> PyResult<Option<Bound<'py, PyAny>>> {
        let py = node.py();
        if depth >= 8 {
            return Ok(None);
        }
        let attrs = node.getattr(intern!(py, "__dict__"))?;
        let Ok(attrs) = attrs.cast_exact::<PyDict>() else {
            return Ok(None);
        };
        let state = with_critical_section(attrs, || {
            let (mut children, mut connector, mut flag) = (None, None, None);
            for (name, value) in attrs.iter() {
                match name.cast_exact::<PyString>().ok()?.to_str().ok()? {
                    "children" => children = value.cast_into_exact::<PyList>().ok(),
                    "connector" => connector = value.cast_into_exact::<PyString>().ok(),
                    "negated" => flag = value.cast_into_exact::<PyBool>().ok(),
                    "contains_aggregate" | "contains_over_clause"
                        if value.is(PyBool::new(py, false)) => {}
                    // The plan finds the aggregate in the annotations of this condition.
                    "contains_aggregate"
                        if (context.annotations.is_some() || context.alias_of.is_some())
                            && value.is(PyBool::new(py, true)) => {}
                    _ => return None,
                }
            }
            Some((children?, connector?, flag?.is_true()))
        });
        let Some((children, connector, flag)) = state else {
            return Ok(None);
        };
        // Django drops an empty group. Its value depends on the parent group.
        if children.is_empty() || !matches!(connector.to_str()?, "AND" | "OR") {
            return Ok(None);
        }
        let Some(pairs) = self.group(&children, context, negated ^ flag, depth + 1)? else {
            return Ok(None);
        };
        let options = PyDict::new(py);
        options.set_item(intern!(py, "_connector"), connector)?;
        options.set_item(intern!(py, "_negated"), flag)?;
        Ok(Some(context.q_cls.call(pairs, Some(&options))?))
    }

    fn condition<'py>(
        &self,
        child: &Bound<'py, PyAny>,
        context: &Context<'_, 'py>,
        negated: bool,
        depth: usize,
    ) -> PyResult<Option<Bound<'py, PyAny>>> {
        let py = child.py();
        let dict = intern!(py, "__dict__");
        let col_type = self.models.get().fields.get().col.bind(py);
        let &Context {
            classes,
            targets,
            joins,
            annotations,
            scoped,
            copies,
            ..
        } = context;
        let class = child.get_type();
        if !class.is_exact_instance_of::<PyType>() {
            return Ok(None);
        }
        let Some(rule) = classes.get_item(&class)? else {
            return Ok(None);
        };
        if rule.is_none() {
            return self.nested(child, context, negated, depth);
        }
        let rule = rule.cast_exact::<PyTuple>()?;
        let name = rule.get_borrowed_item(0)?.cast::<PyString>()?;
        let Ok(guard) = rule.get_borrowed_item(1)?.cast::<Guard>() else {
            return Ok(None);
        };
        if !guard.get().unchanged(py)? {
            return Ok(None);
        }
        let Some((left, rhs, aggregate)) = child
            .getattr(dict)?
            .cast_exact::<PyDict>()
            .ok()
            .and_then(operands)
        else {
            return Ok(None);
        };
        let direct = left.is_exact_instance(col_type);
        let alias = if direct {
            None
        } else if let Some(alias_of) = context.alias_of {
            let alias = alias_of.call1((&left,))?;
            (!alias.is_none()).then_some(alias)
        } else {
            annotations.and_then(|annotations| {
                with_critical_section(annotations, || {
                    annotations
                        .iter()
                        .find_map(|(alias, expr)| expr.is(&left).then_some(alias))
                })
            })
        };
        if let Some(alias) = alias {
            // The plan has the same expression under this alias. It rejects a
            // value whose type does not agree with the output field.
            let op = name.to_str()?;
            if !annotated_value(op, &rhs) {
                return Ok(None);
            }
            let Some(rhs) = literal(op, rhs) else {
                return Ok(None);
            };
            let alias = alias.cast_exact::<PyString>()?.to_str()?;
            let pair = (format!("{alias}__{op}"), rhs);
            return Ok(Some(pair.into_pyobject(py)?.into_any()));
        }
        if !direct && !aggregate {
            // The left side of EXISTS is the expression itself.
            return context.read(child, "", negated);
        }
        if aggregate {
            return Ok(None);
        }
        let reference = left.getattr(dict)?;
        let Ok(reference) = reference.cast_exact::<PyDict>() else {
            return Ok(None);
        };
        let Some((alias, field)) = column(reference) else {
            return Ok(None);
        };
        // Alias bindings come only from the checked graph for this read.
        // A name shared by two tables must use the lookup rules, column
        // index and FK targets of the exact table Django resolved.
        let binding;
        let path;
        let (guard, prefix, targets) = if !scoped && alias.is(self.table.bind(py)) {
            (self, "", targets.as_borrowed())
        } else {
            let Some(joins) = joins else { return Ok(None) };
            let Some(info) = joins.get_item(&alias)? else {
                return Ok(None);
            };
            binding = info.cast_into_exact::<PyTuple>()?;
            let guard = binding.get_borrowed_item(1)?.cast::<SchemaGuard>()?.get();
            if !scoped && !alias.is(guard.table.bind(py)) {
                return Ok(None);
            }
            // Django adds its own IS NOT NULL test for a column of a join
            // that can be null below a negated group.
            if negated && binding.get_borrowed_item(3)?.is_truthy()? {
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
        let known = plain(reference);
        let attrs = field.getattr(dict)?;
        let Ok(attrs) = attrs.cast_exact::<PyDict>() else {
            return Ok(None);
        };
        if !(scoped && known)
            && !matches(attrs, intern!(py, "cached_col"), &left)?
            && !(copies && copied(reference))
        {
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
        let value = if !scoped && rhs.is_exact_instance(col_type) {
            guard.operand(&rhs, &alias, prefix, &targets, negated)?
        } else if let Some(value) = literal(op, rhs.clone()) {
            Some(value)
        } else {
            context.read(&rhs, op, negated)?
        };
        let Some(value) = value else {
            return Ok(None);
        };
        let column = row.get_borrowed_item(2)?.cast_exact::<PyTuple>()?;
        // Django adds its own IS NOT NULL test below a negated group.
        if negated && column.get_borrowed_item(4)?.is_truthy()? {
            return Ok(None);
        }
        let key = column.get_borrowed_item(1)?.cast_exact::<PyString>()?;
        let key = key.to_str()?;
        let pair = (format!("{prefix}{key}__{op}"), value);
        Ok(Some(pair.into_pyobject(py)?.into_any()))
    }
}
