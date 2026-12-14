//! Resolve annotations as they are added. The model schema stays immutable.
//! Annotation IDs stay stable when later operations add joined model columns.

use super::expressions::Expression;
use super::plan::{Function, Kind, Projection, Schema, Select};
use super::predicate::Filter;
use super::sql::{Statement, where_clause};
use super::value::{Scalar, string};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyInt, PyList, PyTuple, PyType};
use std::ops::Range;
use std::sync::Arc;

// Model fields grow from zero. The high bit identifies an annotation
// independently of the number of fields on the current join graph.
pub(super) const ALIAS: usize = 1 << (usize::BITS - 1);

fn comparison_operator(name: &str) -> Option<(&'static str, &'static str)> {
    match name {
        "exact" => Some(("exact", " = ")),
        "gt" => Some(("gt", " > ")),
        "gte" => Some(("gte", " >= ")),
        "lt" => Some(("lt", " < ")),
        "lte" => Some(("lte", " <= ")),
        _ => None,
    }
}

pub(super) struct Annotation {
    pub lookup: Option<&'static str>,
    pub alias: String,
    pub function: Option<Function>,
    pub source: Option<Arc<Expression>>,
    distinct: bool,
    snapshot: Option<Py<PyTuple>>,
    pub filter: Option<(Filter, Statement)>,
    kind: Kind,
}

impl Annotation {
    fn parse(
        schema: &Schema,
        existing: &Annotations,
        input: &Bound<'_, PyTuple>,
        filter: Option<Filter>,
    ) -> Option<Self> {
        if input.len() != 5 {
            return None;
        }
        let alias = string(&input.get_item(0).ok()?)?.to_owned();
        if alias.is_empty()
            || !alias.chars().all(|c| c == '_' || c.is_alphanumeric())
            || schema.find(&alias).is_some()
            || existing.find(&alias).is_some()
        {
            return None;
        }
        let distinct = input
            .get_item(3)
            .ok()?
            .cast_exact::<PyBool>()
            .ok()?
            .is_true();
        let function = input.get_item(1).ok()?;
        let function = if function.is_none() {
            if distinct || filter.is_some() {
                return None;
            }
            None
        } else {
            Some(Function::parse(string(&function)?, distinct)?)
        };
        let raw = input.get_item(2).ok()?;
        let mut lookup = None;
        let (source, snapshot, kind) = if raw.is_none() {
            if function != Some(Function::Count) || distinct || filter.is_some() {
                return None;
            }
            (None, None, Kind::Int4)
        } else {
            let tree = raw.cast_into_exact::<PyTuple>().ok()?;
            let expr = if let Some((name, op)) =
                comparison_operator(string(&tree.get_item(0).ok()?)?)
            {
                if function.is_some() || tree.len() != 3 {
                    return None;
                }
                lookup = Some(name);
                let operand = |i| {
                    existing
                        .expression(schema, tree.get_item(i).ok()?.cast_exact::<PyTuple>().ok()?)
                };
                Expression::comparison(operand(1)?.as_ref(), op, operand(2)?.as_ref())?
            } else {
                existing.expression(schema, &tree)?
            };
            let input_kind = expr.kind?;
            let output = match function {
                Some(f) if !input_kind.supports(f) => return None,
                Some(Function::Count) => Kind::Int4,
                Some(Function::Average) if input_kind.is_integer() => Kind::Float,
                _ => input_kind,
            };
            (Some(expr), Some(tree.unbind()), output)
        };
        let filter = if let Some(filter) = filter {
            let mut statement = Statement::default();
            if !where_clause(schema, &[&filter.predicate], &mut statement)?
                || statement.sql.is_empty()
            {
                return None;
            }
            Some((filter, statement))
        } else {
            None
        };
        Some(Self {
            lookup,
            alias,
            function,
            source,
            distinct,
            snapshot,
            filter,
            kind,
        })
    }

    pub fn group_key(&self) -> bool {
        self.function.is_none() && self.source.as_ref().is_some_and(|s| !s.literal_only())
    }

    fn converter(&self) -> Option<&'static str> {
        let source = self.source.as_ref()?;
        match (self.function, source.kind?) {
            (Some(Function::Count), _) => None,
            (Some(Function::Average), kind) if kind.is_integer() => Some("float"),
            (Some(Function::Sum), Kind::Int8 | Kind::Positive8) => Some("int"),
            // Integer powers can promote a decimal expression to double precision.
            (_, Kind::Decimal) if source.field.is_none() => Some("decimal"),
            // A combined integer expression can produce double precision
            // (PostgreSQL exponentiation) or numeric (SUM of a bigint).
            (_, Kind::Int4 | Kind::Positive4)
                if source.field.is_none() && !source.literal_only() =>
            {
                Some("int")
            }
            _ => None,
        }
    }

    pub fn render<'py>(
        &self,
        sql: &mut String,
        integers: &Bound<'py, PyTuple>,
        params: &mut Vec<Bound<'py, PyAny>>,
        selected: bool,
    ) -> PyResult<()> {
        if let Some(function) = self.function {
            sql.push_str(function.sql());
            sql.push('(');
            if self.distinct {
                sql.push_str("DISTINCT ");
            }
        }
        if let Some(source) = &self.source {
            sql.push_str(&source.sql);
            source.bind(integers, params)?;
        } else {
            sql.push('*');
        }
        if self.function.is_some() {
            sql.push(')');
        }
        if let Some((filter, statement)) = &self.filter {
            let condition = statement.sql.trim_start_matches(" WHERE ");
            // Resolving a referenced aggregate again marks its WhereNode as a
            // resolved condition, even if it has only one child.
            if selected || condition.starts_with('(') || condition.starts_with("NOT (") {
                sql.push_str(" FILTER (WHERE ");
                sql.push_str(condition);
                sql.push(')');
            } else {
                sql.push_str(" FILTER (WHERE (");
                sql.push_str(condition);
                sql.push_str("))");
            }
            for &(_, value) in &statement.binds {
                params.push(filter.bind(value, integers)?);
            }
        }
        Ok(())
    }
}

/// Column layout used by both SQL generation and row decoding.
pub(super) struct Output<'a> {
    pub field: usize,
    pub name: &'a str,
    pub aliased: bool,
}

#[derive(Default, Clone)]
pub(super) struct Annotations {
    pub items: Vec<Arc<Annotation>>,
    selected: u64,
    // The minimum GROUP BY at the time an aggregate was added. A later
    // values() may hide one of these columns without removing a group key.
    pub groups: Option<Vec<usize>>,
    pub comparison_paths: u64,
}

impl Annotations {
    pub fn get(&self, field: usize) -> Option<&Annotation> {
        self.items.get(field.checked_sub(ALIAS)?).map(Arc::as_ref)
    }

    pub fn find(&self, name: &str) -> Option<usize> {
        Some(ALIAS + self.items.iter().position(|a| a.alias == name)?)
    }

    pub fn visible(&self, field: usize) -> bool {
        self.selected & (1 << (field - ALIAS)) != 0
    }

    pub fn mask(&mut self, schema: &Schema, fields: &[usize], was_model: bool) {
        if !fields.is_empty() {
            self.selected = 0;
            for &field in fields {
                if let Some(i) = field.checked_sub(ALIAS) {
                    self.selected |= 1 << i;
                }
            }
        }
        if was_model && self.groups.is_some() {
            self.model_groups(schema);
        }
    }

    fn model_groups(&mut self, schema: &Schema) {
        // Query.group_by=True isn't frozen until set_values() or exists().
        let mut groups = vec![schema.pk_order.field];
        groups.extend(self.items.iter().enumerate().filter_map(|(i, a)| {
            (self.selected & (1 << i) != 0 && a.group_key()).then_some(ALIAS + i)
        }));
        self.groups = Some(groups);
    }

    pub fn output<'a>(
        &'a self,
        schema: &'a Schema,
        projection: Option<&'a Projection>,
    ) -> Vec<Output<'a>> {
        if let Some(p) = projection
            && !p.fields.is_empty()
        {
            return p
                .fields
                .iter()
                .zip(&p.names)
                .map(|(&field, name)| Output {
                    field,
                    name,
                    aliased: true,
                })
                .collect();
        }
        let base = schema.fields[..schema.width()]
            .iter()
            .enumerate()
            .map(|(field, f)| Output {
                field,
                name: &f.attname,
                aliased: false,
            });
        let selected = self.items.iter().enumerate().filter_map(|(index, a)| {
            (self.selected & (1 << index) != 0).then_some(Output {
                field: ALIAS + index,
                name: &a.alias,
                aliased: true,
            })
        });
        base.chain(selected).collect()
    }

    pub fn shape<'py>(
        &self,
        schema: &Schema,
        projection: Option<&Projection>,
        py: Python<'py>,
    ) -> PyResult<(Bound<'py, PyTuple>, Bound<'py, PyTuple>)> {
        let columns = self.output(schema, projection);
        let names = PyTuple::new(py, columns.iter().map(|c| c.name))?;
        let casts = columns
            .iter()
            .enumerate()
            .filter_map(|(index, column)| Some((index, self.get(column.field)?.converter()?)))
            .collect::<Vec<_>>();
        Ok((names, PyTuple::new(py, casts)?))
    }

    pub fn add(
        &mut self,
        schema: &Schema,
        projection: &mut Option<Arc<Projection>>,
        q_cls: &Bound<'_, PyType>,
        inputs: &Bound<'_, PyTuple>,
        select: bool,
    ) -> PyResult<Option<Range<usize>>> {
        let start = self.items.len();
        if inputs.is_empty() || start + inputs.len() > 64 {
            return Ok(None);
        }
        let py = q_cls.py();
        for raw in inputs {
            let Ok(input) = raw.cast_exact::<PyTuple>() else {
                return Ok(None);
            };
            if input.len() != 5 {
                return Ok(None);
            }
            let condition = input.get_item(4)?;
            let filter = if condition.is_none() {
                None
            } else {
                if !condition.is_exact_instance(q_cls) {
                    return Ok(None);
                }
                let args = PyTuple::new(py, [condition])?;
                let Some(filter) = Filter::parse(schema, q_cls, &args, &PyDict::new(py), false)?
                else {
                    return Ok(None);
                };
                Some(filter)
            };
            let Some(item) = Annotation::parse(schema, self, input, filter) else {
                return Ok(None);
            };
            if select {
                self.selected |= 1 << self.items.len();
                if let Some(p) = projection
                    && !p.fields.is_empty()
                {
                    let p = Arc::make_mut(p);
                    p.fields.push(ALIAS + self.items.len());
                    p.names.push(item.alias.clone());
                }
            }
            self.items.push(Arc::new(item));
        }
        if self.items[start..].iter().any(|a| a.function.is_some()) {
            let mut groups = Vec::new();
            if let Some(p) = projection
                && !p.fields.is_empty()
            {
                groups.extend(
                    p.fields
                        .iter()
                        .copied()
                        .filter(|&field| self.get(field).is_none_or(Annotation::group_key)),
                );
                self.groups = Some(groups);
            } else {
                self.model_groups(schema);
            }
        } else if projection.is_none() && self.groups.is_some() {
            self.model_groups(schema);
        }
        // Lookup groups by its inputs. Other scalar annotations group by the result.
        if self.groups.is_some() && self.items.iter().any(|item| item.lookup.is_some()) {
            return Ok(None);
        }
        Ok(Some(start..self.items.len()))
    }

    pub fn replay<'py>(
        &self,
        range: Range<usize>,
        q_cls: &Bound<'py, PyType>,
    ) -> PyResult<Bound<'py, PyList>> {
        let py = q_cls.py();
        let bindings = PyList::empty(py);
        for item in &self.items[range] {
            let condition = match &item.filter {
                Some((filter, _)) => Some(filter.replay(q_cls)?.0.get_item(0)?),
                None => None,
            };
            bindings.append((
                &item.alias,
                item.function.map(Function::sql),
                item.snapshot.as_ref(),
                item.distinct,
                condition,
            ))?;
        }
        Ok(bindings)
    }

    fn expression(&self, schema: &Schema, tree: &Bound<'_, PyTuple>) -> Option<Arc<Expression>> {
        Expression::parse(tree, &|name| {
            if let Some(field) = schema.find(name) {
                return Expression::column(schema, field);
            }
            let reference = self.get(self.find(name)?)?;
            if reference.function.is_some() || reference.lookup.is_some() {
                return None;
            }
            reference.source.clone()
        })
    }

    pub fn scalar_comparison(
        &self,
        schema: &Schema,
        kwargs: &Bound<'_, PyDict>,
        after: usize,
    ) -> Option<Comparison> {
        if !kwargs.is_exact_instance_of::<PyDict>() || kwargs.len() != 1 {
            return None;
        }
        let (raw, value) = kwargs.iter().next()?;
        self.comparison(schema, string(&raw)?, Input::Scalar(&value), after)
    }

    pub fn comparison(
        &self,
        schema: &Schema,
        key: &str,
        input: Input<'_, '_>,
        after: usize,
    ) -> Option<Comparison> {
        let resolve = |name: &str| self.find(name).or_else(|| schema.find(name));
        let (field, lookup) = if let Some(field) = resolve(key) {
            (field, "exact")
        } else {
            let (name, lookup) = key.rsplit_once("__")?;
            (resolve(name)?, lookup)
        };
        let (lookup, operator) = comparison_operator(lookup)?;
        let (kind, target, having) = if let Some(item) = self.get(field) {
            // Use the output field's registry unless Django synthesizes one.
            let target = item.source.as_ref().and_then(|source| {
                (item.function != Some(Function::Count) && source.kind == Some(item.kind))
                    .then_some(source.field)
                    .flatten()
            });
            (item.kind, target, item.function.is_some())
        } else {
            // Scalar predicates on ordinary fields go through Filter::parse.
            if !matches!(input, Input::Expression(_)) {
                return None;
            }
            (schema.fields.get(field)?.kind, Some(field), false)
        };
        if kind == Kind::Other {
            return None;
        }
        let value = match input {
            Input::Scalar(value) => {
                if value.is_none() || kind == Kind::Bool {
                    return None;
                }
                let value_kind = if kind == Kind::Float && value.is_exact_instance_of::<PyInt>() {
                    Kind::Int8
                } else {
                    kind
                };
                Right::Scalar(Scalar::read(value_kind, value)?)
            }
            Input::Expression(tree) => {
                // Nonaggregate columns in HAVING also affect the grouping.
                if having {
                    return None;
                }
                let expr = self.expression(schema, tree)?;
                if expr.literal_only() || expr.kind.is_none() {
                    return None;
                }
                Right::Expression(expr, tree.clone().unbind())
            }
        };
        if let Some(index) = target {
            let field = &schema.fields[index];
            if field.name != field.attname {
                return None;
            }
        } else if !matches!(kind, Kind::Int4 | Kind::Float) {
            return None;
        }
        Some(Comparison {
            key: key.into(),
            field,
            operator,
            lookup,
            target,
            kind,
            value,
            having,
            after,
        })
    }
}

pub(super) enum Input<'a, 'py> {
    Scalar(&'a Bound<'py, PyAny>),
    Expression(&'a Bound<'py, PyTuple>),
}

pub(super) enum Right {
    Scalar(Scalar),
    Expression(Arc<Expression>, Py<PyTuple>),
}

pub(super) struct Comparison {
    pub key: String,
    pub field: usize,
    pub operator: &'static str,
    pub lookup: &'static str,
    pub target: Option<usize>,
    pub kind: Kind,
    pub value: Right,
    /// Number of preceding regular filters, used to preserve bind order.
    pub after: usize,
    pub having: bool,
}

impl Select {
    pub fn annotate(
        &mut self,
        schema: &Schema,
        q_cls: &Bound<'_, PyType>,
        inputs: &Bound<'_, PyTuple>,
        select: bool,
    ) -> PyResult<Option<Range<usize>>> {
        let annotations = self.annotations.get_or_insert_with(Arc::default);
        Arc::make_mut(annotations).add(schema, &mut self.projection, q_cls, inputs, select)
    }
}
