//! Read already-resolved predicates for one operation on a shared QuerySet.
//! No references to the parent lookup objects survive this call.

use super::super::operand::Snapshot;
use super::super::value::immutable;
use super::{Guard, SchemaGuard, matches};
use pyo3::intern;
use pyo3::prelude::*;
use pyo3::sync::PyOnceLock;
use pyo3::sync::critical_section::with_critical_section;
use pyo3::types::{PyBool, PyDict, PyFloat, PyInt, PyList, PyString, PyTuple, PyType};
use std::cell::RefCell;

fn primitive(value: &Bound<'_, PyAny>) -> bool {
    value.is_exact_instance_of::<PyInt>()
        || value.is_exact_instance_of::<PyString>()
        || value.is_exact_instance_of::<PyBool>()
        || value.is_exact_instance_of::<PyFloat>()
}

fn constant(value: &Bound<'_, PyAny>) -> bool {
    primitive(value) || immutable(value)
}

/// Tell if a value is a stock BooleanField.
fn boolean(value: &Bound<'_, PyAny>) -> bool {
    static CLASS: PyOnceLock<Py<PyType>> = PyOnceLock::new();
    CLASS
        .import(value.py(), "django.db.models", "BooleanField")
        .is_ok_and(|class| value.is_exact_instance(class))
}

/// The two sides of a lookup, and whether Django found an aggregate in it. The
/// last flag tells if the caller built the lookup and Django only resolved it.
type Sides<'py> = (Bound<'py, PyAny>, Bound<'py, PyAny>, bool, bool);

fn operands<'py>(attrs: &Bound<'py, PyDict>) -> Option<Sides<'py>> {
    // Check each key before hashing anything. In particular, no descriptor or
    // user-defined equality method may run during speculative compilation.
    with_critical_section(attrs, || {
        let mut left = None;
        let mut right = None;
        let mut direct = false;
        let mut aggregate = false;
        let mut inline = false;
        for (name, value) in attrs.iter() {
            match name.cast_exact::<PyString>().ok()?.to_str().ok()? {
                "lhs" => left = Some(value),
                "rhs" => right = Some(value),
                "bilateral_transforms" => direct = value.cast_exact::<PyList>().ok()?.is_empty(),
                "contains_aggregate" => aggregate = value.cast_exact::<PyBool>().ok()?.is_true(),
                "contains_over_clause" if value.is(PyBool::new(attrs.py(), false)) => {}
                // Django caches this field when an XOR or a WHEN reads the lookup.
                "output_field" if boolean(&value) => {}
                "is_summary" if value.is(PyBool::new(attrs.py(), false)) => inline = true,
                "_constructor_args" => {}
                _ => return None,
            }
        }
        direct.then_some((left?, right?, aggregate, inline))
    })
}

/// A constant has one meaning for each of these lookups.
/// The caller checks the items of a list.
fn annotated_value(name: &str, rhs: &Bound<'_, PyAny>) -> bool {
    let text = rhs.is_exact_instance_of::<PyString>();
    let number = rhs.is_exact_instance_of::<PyInt>() || rhs.is_exact_instance_of::<PyFloat>();
    let flag = rhs.is_exact_instance_of::<PyBool>();
    match name {
        "exact" => number || text || flag || immutable(rhs),
        "gt" | "gte" | "lt" | "lte" => number || text || immutable(rhs),
        "iexact" | "contains" | "icontains" | "startswith" | "istartswith" | "endswith"
        | "iendswith" | "regex" | "iregex" => text,
        "isnull" => flag,
        "in" | "range" => true,
        _ => false,
    }
}

fn literal<'py>(name: &str, rhs: Bound<'py, PyAny>) -> Option<Bound<'py, PyAny>> {
    if !matches!(name, "in" | "range") {
        return constant(&rhs).then_some(rhs);
    }
    let values = if let Ok(items) = rhs.cast_exact::<PyList>() {
        items.to_tuple()
    } else {
        rhs.cast_into_exact::<PyTuple>().ok()?
    };
    if values.iter_borrowed().all(|v| v.is_none() || constant(&v)) {
        Some(values.into_any())
    } else {
        None
    }
}

fn contains_none(values: &Bound<'_, PyAny>) -> bool {
    values
        .cast_exact::<PyTuple>()
        .is_ok_and(|items| items.iter_borrowed().any(|item| item.is_none()))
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

/// The number of IS NOT NULL tests that Django added for each comparison.
#[derive(Default)]
pub(in crate::orm) struct Guards {
    pub tests: Vec<usize>,
    /// The plan must find the same number from the types of its joins.
    pub optional: bool,
    /// A nested group has the type of a relation's target on a local column.
    target: bool,
    /// A nested group can have an aggregate.
    alias: bool,
}

/// The live lookup rules and targets of one read.
struct Context<'a, 'py> {
    guards: RefCell<Guards>,
    col_type: &'a Py<PyType>,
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

/// The nullable columns of one comparison. Django puts an IS NOT NULL test
/// beside the comparison for each of them below a negated group.
#[derive(Default)]
struct Columns<'py> {
    columns: Vec<(Bound<'py, PyString>, Bound<'py, PyAny>)>,
    /// Only the type of a join decides if Django adds the test.
    optional: bool,
}

/// A date or time function that Django puts around the column of a lookup.
struct Transform<'py> {
    name: Bound<'py, PyString>,
    /// The lookups and the functions of its output field.
    outputs: Bound<'py, PyDict>,
    source: Bound<'py, PyAny>,
}

impl<'py> Context<'_, 'py> {
    /// Read a stock transform. Its dictionary must have only the state of the constructor.
    fn transform(&self, node: &Bound<'py, PyAny>) -> PyResult<Option<Transform<'py>>> {
        let py = node.py();
        let Some(rule) = self.classes.get_item(node.get_type())? else {
            return Ok(None);
        };
        let Ok(rule) = rule.cast_into_exact::<PyTuple>() else {
            return Ok(None);
        };
        if rule.len() != 3 {
            return Ok(None);
        }
        let Ok(guard) = rule.get_borrowed_item(1)?.cast::<Guard>() else {
            return Ok(None);
        };
        if !guard.get().unchanged(py)? {
            return Ok(None);
        }
        let attrs = node.getattr(intern!(py, "__dict__"))?;
        let Ok(attrs) = attrs.cast_exact::<PyDict>() else {
            return Ok(None);
        };
        let source = with_critical_section(attrs, || {
            let mut source = None;
            for (name, value) in attrs.iter() {
                match name.cast_exact::<PyString>().ok()?.to_str().ok()? {
                    "source_expressions" => {
                        let items = value.cast_exact::<PyList>().ok()?.to_tuple();
                        source = (items.len() == 1).then(|| items.get_item(0).ok()).flatten();
                    }
                    "extra" if value.cast_exact::<PyDict>().is_ok_and(|d| d.is_empty()) => {}
                    "tzinfo" if value.is_none() => {}
                    "_constructor_args" | "identity" => {}
                    "is_summary"
                    | "contains_aggregate"
                    | "contains_over_clause"
                    | "contains_subquery"
                    | "possibly_multivalued"
                        if value.is(PyBool::new(py, false)) => {}
                    _ => return None,
                }
            }
            source
        });
        let Some(source) = source else {
            return Ok(None);
        };
        Ok(Some(Transform {
            name: rule.get_item(0)?.cast_into()?,
            outputs: rule.get_item(2)?.cast_into()?,
            source,
        }))
    }

    /// Tell if a lookup is the IS NOT NULL test that Django adds for a column.
    fn not_null(
        &self,
        node: &Bound<'py, PyAny>,
        (alias, target): &(Bound<'py, PyString>, Bound<'py, PyAny>),
    ) -> PyResult<bool> {
        let py = node.py();
        let dict = intern!(py, "__dict__");
        let col_type = self.col_type.bind(py);
        let Some(rule) = self.classes.get_item(node.get_type())? else {
            return Ok(false);
        };
        let Ok(rule) = rule.cast_exact::<PyTuple>() else {
            return Ok(false);
        };
        if rule.get_borrowed_item(0)?.cast::<PyString>()?.to_str()? != "isnull" {
            return Ok(false);
        }
        let Ok(guard) = rule.get_borrowed_item(1)?.cast::<Guard>() else {
            return Ok(false);
        };
        if !guard.get().unchanged(py)? {
            return Ok(false);
        }
        let Some((left, rhs, false, false)) = node
            .getattr(dict)?
            .cast_exact::<PyDict>()
            .ok()
            .and_then(operands)
        else {
            return Ok(false);
        };
        if !rhs.is(PyBool::new(py, false)) || !left.is_exact_instance(col_type) {
            return Ok(false);
        }
        let attrs = left.getattr(dict)?;
        let Ok(attrs) = attrs.cast_exact::<PyDict>() else {
            return Ok(false);
        };
        Ok(plain(attrs)
            && reference(attrs).is_some_and(|(source, field, _)| {
                field.is(target) && source.to_str().ok() == alias.to_str().ok()
            }))
    }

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
    ) -> PyResult<Option<(Bound<'py, PyTuple>, Guards)>> {
        let context = Context {
            guards: RefCell::default(),
            col_type: &self.models.get().fields.get().col,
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
        let args = self.group(children, &context, false, 0)?;
        let guards = context.guards.into_inner();
        // Django compares the key of the group with the type of the column too.
        // The plan has only the column, and cannot find the keys of this HAVING.
        if guards.target && guards.alias {
            return Ok(None);
        }
        Ok(args.map(|args| (args, guards)))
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
            guards: RefCell::default(),
            col_type: &self.models.get().fields.get().col,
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
        let condition = self.nested(node, &context, false, 0)?;
        // The plan resolves this condition before it knows the joins.
        Ok(condition.filter(|_| !context.guards.into_inner().optional))
    }

    /// Describe an F() operand on the same table as the column it compares.
    fn operand<'py>(
        &self,
        rhs: &Bound<'py, PyAny>,
        alias: &Bound<'py, PyString>,
        prefix: &str,
        targets: &Bound<'py, PyDict>,
        nullable: Option<&mut Columns<'py>>,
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
            None => field.clone(),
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
        if let Some(nullable) = nullable
            && column.get_borrowed_item(4)?.is_truthy()?
        {
            nullable.columns.push((source, field));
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
        let mut nullable = Columns::default();
        let mut items = children.iter_borrowed().peekable();
        while let Some(child) = items.next() {
            let Some(pair) = self.condition(&child, context, negated, depth, &mut nullable)? else {
                return Ok(None);
            };
            // The plan adds the same tests again.
            let mut tests = 0;
            for (i, column) in nullable.columns.drain(..).enumerate() {
                let found = match items.peek() {
                    Some(test) => context.not_null(test, &column)?,
                    None => false,
                };
                if found {
                    items.next();
                    tests += 1;
                } else if i != 0 || !nullable.optional {
                    return Ok(None);
                }
            }
            if let Ok(pair) = pair.cast_exact::<PyTuple>() {
                let mut guards = context.guards.borrow_mut();
                guards.tests.push(tests);
                guards.optional |= std::mem::take(&mut nullable.optional);
                debug_assert_eq!(pair.len(), 2);
            }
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
                    // A condition that is also an annotation has these.
                    "output_field" if boolean(&value) => {}
                    "resolved" if value.is(PyBool::new(py, true)) => {}
                    _ => return None,
                }
            }
            Some((children?, connector?, flag?.is_true()))
        });
        let Some((children, connector, flag)) = state else {
            return Ok(None);
        };
        // Django drops an empty group. Its value depends on the parent group.
        let valid = match connector.to_str()? {
            "AND" | "OR" => !children.is_empty(),
            "XOR" => children.len() > 1,
            _ => false,
        };
        if !valid {
            return Ok(None);
        }
        let Some(pairs) = self.group(&children, context, negated ^ flag, depth + 1)? else {
            return Ok(None);
        };
        // Outside an AND group, Django puts a comparison and its IS NOT NULL
        // test in a group of their own.
        if !flag && pairs.len() == 1 && children.len() > 1 && connector.to_str()? == "AND" {
            return Ok(Some(pairs.get_item(0)?));
        }
        // An IS NOT NULL test directly in an OR group has another meaning.
        if pairs.len() != children.len() && connector.to_str()? != "AND" {
            return Ok(None);
        }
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
        nullable: &mut Columns<'py>,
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
        // A transform is not a condition.
        if rule.len() != 2 {
            return Ok(None);
        }
        let name = rule.get_borrowed_item(0)?.cast::<PyString>()?;
        let Ok(guard) = rule.get_borrowed_item(1)?.cast::<Guard>() else {
            return Ok(None);
        };
        if !guard.get().unchanged(py)? {
            return Ok(None);
        }
        let Some((mut left, rhs, aggregate, inline)) = child
            .getattr(dict)?
            .cast_exact::<PyDict>()
            .ok()
            .and_then(operands)
        else {
            return Ok(None);
        };
        if inline {
            // This lookup has no null test, and it can compare a column with an expression.
            if aggregate {
                return Ok(None);
            }
            context.guards.borrow_mut().alias |= depth > 0;
            return context.read(child, "", negated);
        }
        let mut direct = left.is_exact_instance(col_type);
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
            context.guards.borrow_mut().alias |= depth > 0;
            let alias = alias.cast_exact::<PyString>()?.to_str()?;
            let pair = (format!("{alias}__{op}"), rhs);
            return Ok(Some(pair.into_pyobject(py)?.into_any()));
        }
        // The name and the class that the field must have in its registry.
        let mut entry = (name.to_owned(), class.clone());
        let mut suffix = String::new();
        if !direct && !aggregate {
            while suffix.len() < 32
                && let Some(transform) = context.transform(&left)?
            {
                if !matches(&transform.outputs, &entry.0, &entry.1)? {
                    return Ok(None);
                }
                suffix.insert_str(0, transform.name.to_str()?);
                suffix.insert_str(0, "__");
                entry = (transform.name, left.get_type());
                left = transform.source;
            }
            direct = left.is_exact_instance(col_type);
            if !direct && !suffix.is_empty() {
                return Ok(None);
            }
        }
        if !direct && !aggregate {
            context.guards.borrow_mut().alias |= depth > 0;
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
        let Some((alias, field, output)) = self::reference(reference) else {
            return Ok(None);
        };
        // Alias bindings come only from the checked graph for this read.
        // A name shared by two tables must use the lookup rules, column
        // index and FK targets of the exact table Django resolved.
        let binding;
        let path;
        // The names of the columns that link two models through this table.
        let mut links = None;
        // The reverse relation that joins this table.
        let mut relation = None;
        let (guard, prefix, targets, optional) = if !scoped && alias.is(self.table.bind(py)) {
            (self, "", targets.as_borrowed(), false)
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
            path = binding.get_borrowed_item(0)?.cast_exact::<PyString>()?;
            match binding.len() {
                4 => {}
                5 => links = Some(binding.get_item(4)?.cast_into_exact::<PyDict>()?),
                _ => relation = Some(binding.get_item(5)?),
            }
            (
                guard,
                path.to_str()?,
                binding.get_borrowed_item(2)?.cast_exact::<PyDict>()?,
                binding.get_borrowed_item(3)?.is_truthy()?,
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
        let target = targets.get_item(i)?;
        // Django compares group__id with the local column of the foreign key.
        // The Col and the lookup then have the type of the target field.
        let reverse = relation.is_some_and(|relation| output.is(&relation));
        let related = !output.is(&field);
        if reverse {
            // Django compares a bare reverse relation with the primary key.
            if !suffix.is_empty() || !guard.pk.bind(py).is(&field) {
                return Ok(None);
            }
        } else if related {
            let Some(target) = &target else {
                return Ok(None);
            };
            if !output.is(target.cast::<PyTuple>()?.get_borrowed_item(1)?) || !suffix.is_empty() {
                return Ok(None);
            }
        }
        context.guards.borrow_mut().target |= related && annotations.is_some() && depth > 0;
        let allowed = row.get_borrowed_item(3)?.cast_exact::<PyDict>()?;
        // The rules contain only the stock lookups of a target field.
        let compatible = related
            && matches!(
                name.to_str()?,
                "exact" | "gt" | "gte" | "lt" | "lte" | "in" | "isnull"
            );
        if !matches(&allowed, &entry.0, &entry.1)? && !compatible {
            return Ok(None);
        }
        let known = plain(reference);
        let attrs = field.getattr(dict)?;
        let Ok(attrs) = attrs.cast_exact::<PyDict>() else {
            return Ok(None);
        };
        if !(scoped && known)
            && !matches(attrs, intern!(py, "cached_col"), &left)?
            && !((copies || related) && copied(reference))
        {
            return Ok(None);
        }
        if let Some(rel) = target {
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
        let column = row.get_borrowed_item(2)?.cast_exact::<PyTuple>()?;
        let guarded = negated && op != "isnull";
        if guarded {
            if column.get_borrowed_item(4)?.is_truthy()? {
                // Django 6.1 has another test if the caller listed None.
                if op == "in" && literal(op, rhs.clone()).is_some_and(|v| contains_none(&v)) {
                    return Ok(None);
                }
                nullable.columns.push((alias.clone(), field.clone()));
            } else if optional {
                nullable.columns.push((alias.clone(), field.clone()));
                nullable.optional = true;
            }
        }
        let is_col = rhs.is_exact_instance(col_type);
        let value = if !suffix.is_empty() {
            literal(op, rhs)
        } else if is_col
            && !scoped
            && let Some(value) = guard.operand(
                &rhs,
                &alias,
                prefix,
                &targets,
                guarded.then_some(&mut *nullable),
            )?
        {
            Some(value)
        } else if let Some(value) = literal(op, rhs.clone()) {
            Some(value)
        } else if related && annotations.is_some() {
            None
        } else {
            context.guards.borrow_mut().alias |= depth > 0;
            context.read(&rhs, op, negated)?
        };
        let Some(value) = value else {
            return Ok(None);
        };
        let key = column.get_borrowed_item(1)?.cast_exact::<PyString>()?;
        let key = key.to_str()?;
        let name = match links {
            None if reverse && !prefix.is_empty() => {
                format!("{}__{op}", prefix.trim_end_matches("__"))
            }
            None => format!("{prefix}{key}{suffix}__{op}"),
            Some(links) => match links.get_item(i)? {
                Some(path) => format!("{}__{op}", path.cast_exact::<PyString>()?.to_str()?),
                None => return Ok(None),
            },
        };
        let pair = (name, value);
        Ok(Some(pair.into_pyobject(py)?.into_any()))
    }
}
