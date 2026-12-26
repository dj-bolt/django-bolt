//! Resolve annotations as they are added. The model schema stays immutable.
//! Annotation IDs stay stable when later operations add joined model columns.

use super::expressions::{Context, Expression, Top};
use super::plan::{Function, Kind, Projection, Schema, Select};
use super::predicate::Filter;
use super::query::Subquery;
use super::sql::{self, Clause, Statement};
use super::value::{Scalar, string};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyInt, PyList, PyString, PyTuple, PyType};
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

/// Split the lookup from the name of an annotation. Django reads the first
/// underscore of x___gt as a part of the lookup.
pub(super) fn split_lookup(key: &str) -> Option<(&str, &str)> {
    key.rsplit_once("__")
        .filter(|(name, _)| !name.ends_with('_'))
}

/// The FILTER of an aggregate.
pub(super) struct Condition {
    pub filter: Arc<Filter>,
    pub statement: Statement,
    /// Django adds parentheses when it resolves the aggregate again.
    single: bool,
}

pub(super) struct Annotation {
    pub lookup: Option<&'static str>,
    pub alias: String,
    pub function: Option<Function>,
    pub source: Option<Arc<Expression>>,
    distinct: bool,
    snapshot: Option<Py<PyTuple>>,
    pub filter: Option<Condition>,
    pub kind: Kind,
    /// Set for a subquery. The value tells if a filter can compare its result.
    nested: Option<bool>,
    /// Set for a Q. Django groups by the columns of its lookups.
    condition: bool,
}

impl Annotation {
    fn parse(
        schema: &Schema,
        existing: &Annotations,
        q_cls: &Bound<'_, PyType>,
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
        let mut nested = None;
        let mut condition = false;
        let (source, snapshot, kind) = if raw.is_none() {
            if function != Some(Function::Count) || distinct || filter.is_some() {
                return None;
            }
            (None, None, Kind::Int4)
        } else {
            let tree = raw.cast_into_exact::<PyTuple>().ok()?;
            let expr = if let Ok(operand) = tree.get_item(1).ok()?.cast_exact::<Subquery>() {
                if function.is_some() || tree.len() != 2 {
                    return None;
                }
                nested = Some(operand.get().is_comparable());
                Expression::subquery(operand, schema)?
            } else if let Some((name, expr)) = existing.lookup(schema, q_cls, &tree) {
                if function.is_some() {
                    return None;
                }
                lookup = Some(name);
                expr
            } else {
                condition = string(&tree.get_item(0).ok()?)? == "Q";
                if condition && function.is_some() {
                    return None;
                }
                existing.expression(schema, Some(q_cls), &tree, false)?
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
            let (statement, Clause::Terms(_), single) = sql::condition(schema, &filter.predicate)?
            else {
                return None;
            };
            Some(Condition {
                filter: Arc::new(filter),
                statement,
                single,
            })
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
            nested,
            condition,
        })
    }

    /// The SQL of an annotation that only renames a column.
    pub fn column<'a>(&self, schema: &'a Schema) -> Option<&'a str> {
        let field = self
            .source
            .as_ref()
            .filter(|_| self.function.is_none())?
            .field?;
        schema.columns.get(field).map(String::as_str)
    }

    pub fn is_literal(&self) -> bool {
        self.function.is_none() && self.source.as_ref().is_some_and(|s| s.literal_only())
    }

    pub fn is_subquery(&self) -> bool {
        self.nested.is_some()
    }

    pub fn group_key(&self) -> bool {
        self.function.is_none() && self.source.as_ref().is_some_and(|s| !s.literal_only())
    }

    /// Reuse the source field's lookup registry unless Django created an
    /// independent output field for the expression (e.g. Count or Avg).
    pub fn lookup_target(&self, schema: &Schema) -> Option<(Kind, Option<usize>)> {
        if let Some(comparable) = self.nested {
            return comparable.then_some((self.kind, None));
        }
        if self.function.is_none()
            && self
                .source
                .as_ref()
                .is_some_and(|source| matches!(source.top, Top::Year))
        {
            return None;
        }
        let target = self.source.as_ref().and_then(|source| {
            (self.function != Some(Function::Count) && source.kind == Some(self.kind))
                .then_some(source.output)
                .flatten()
        });
        if let Some(index) = target {
            let field = &schema.fields[index];
            if field.name != field.attname || self.kind == Kind::Other {
                return None;
            }
        } else if !matches!(
            self.kind,
            Kind::Int4
                | Kind::Int8
                | Kind::Float
                | Kind::Text
                | Kind::LongText
                | Kind::Bool
                | Kind::Date
                | Kind::DateTime
                | Kind::NaiveDateTime
                | Kind::Time
                | Kind::Duration
        ) {
            return None;
        }
        Some((self.kind, target))
    }

    /// Name the conversion of a value. A time zone comes with its name.
    fn converter<'py>(&self, py: Python<'py>) -> PyResult<Option<Bound<'py, PyAny>>> {
        let source = self.source.as_ref().filter(|_| self.function.is_none());
        if let Some(Top::Aware(tzinfo)) = source.map(|source| &source.top) {
            return Ok(Some(("aware", tzinfo).into_pyobject(py)?.into_any()));
        }
        let name = self.conversion();
        Ok(name.map(|name| PyString::intern(py, name).into_any()))
    }

    fn conversion(&self) -> Option<&'static str> {
        if self.nested.is_some() {
            // The driver decodes the type of the inner column.
            return None;
        }
        let source = self.source.as_ref()?;
        if let (None, Top::Convert(name)) = (self.function, &source.top) {
            return Some(name);
        }
        match (self.function, source.kind?) {
            (Some(Function::Count), _) => None,
            (Some(Function::Average), kind) if kind.is_integer() => Some("float"),
            (Some(Function::Sum), Kind::Int8 | Kind::Positive8) => Some("int"),
            // The driver can bind a float literal as a numeric.
            (_, Kind::Float) if source.field.is_none() => Some("float"),
            // Integer powers can promote a decimal expression to double precision.
            (_, Kind::Decimal) if source.field.is_none() => Some("decimal"),
            // A combined integer expression can produce double precision
            // (PostgreSQL exponentiation) or numeric (SUM of a bigint).
            (_, kind)
                if kind.is_integer()
                    && !kind.is_auto()
                    && source.field.is_none()
                    && !source.literal_only() =>
            {
                Some("int")
            }
            _ => None,
        }
    }

    fn render_sql(&self, sql: &mut String, selected: bool) {
        if let Some(function) = self.function {
            sql.push_str(function.sql());
            sql.push('(');
            if self.distinct {
                sql.push_str("DISTINCT ");
            }
        }
        if let Some(source) = &self.source {
            sql.push_str(if selected {
                &source.sql
            } else {
                source.resolved_sql()
            });
        } else {
            sql.push('*');
        }
        if self.function.is_some() {
            sql.push(')');
        }
        if let Some(condition) = &self.filter {
            // Resolving a referenced aggregate again marks its WhereNode as a
            // resolved condition, even if it has only one child.
            let (open, close) = if condition.single && !selected {
                (" FILTER (WHERE (", "))")
            } else {
                (" FILTER (WHERE ", ")")
            };
            sql.push_str(open);
            sql.push_str(&condition.statement.sql);
            sql.push_str(close);
        }
    }

    pub fn render<'py>(
        &self,
        sql: &mut String,
        integers: &Bound<'py, PyTuple>,
        params: &mut Vec<Bound<'py, PyAny>>,
        selected: bool,
    ) -> PyResult<()> {
        self.render_sql(sql, selected);
        if let Some(source) = &self.source {
            source.bind(integers, params)?;
        }
        if let Some(Condition {
            filter, statement, ..
        }) = &self.filter
        {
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
    /// The group keys that Django resolved to the alias of an annotation.
    pub group_references: u64,
    pub comparison_paths: u64,
    pub comparison_required: u64,
    /// Joins of earlier filters that the condition of an annotation makes OUTER.
    pub promoted: u64,
}

impl Annotations {
    pub fn get(&self, field: usize) -> Option<&Annotation> {
        self.items.get(field.checked_sub(ALIAS)?).map(Arc::as_ref)
    }

    pub fn find(&self, name: &str) -> Option<usize> {
        Some(ALIAS + self.items.iter().position(|a| a.alias == name)?)
    }

    /// The conditions in this annotation: its FILTER and those of each CASE.
    pub fn conditions(&self, index: usize) -> impl Iterator<Item = &Arc<Filter>> {
        let item = &self.items[index];
        let nested = item.source.iter().flat_map(|source| &source.filters);
        nested.chain(item.filter.iter().map(|condition| &condition.filter))
    }

    pub fn visible(&self, field: usize) -> bool {
        self.selected & (1 << (field - ALIAS)) != 0
    }

    pub fn width(&self) -> usize {
        self.selected.count_ones() as usize
    }

    /// The selected annotations in the order of a model row.
    pub fn visible_columns(&self) -> Vec<(usize, &str)> {
        self.items
            .iter()
            .enumerate()
            .filter(|(i, _)| self.selected & (1 << i) != 0)
            .map(|(i, item)| (ALIAS + i, item.alias.as_str()))
            .collect()
    }

    /// Select a column under an alias that Django generates. It has no lookups.
    pub fn add_column(&mut self, schema: &Schema, field: usize, alias: &str) -> Option<()> {
        if self.items.len() >= 64 || self.find(alias).is_some() {
            return None;
        }
        let source = Expression::column(schema, field)?;
        self.selected |= 1 << self.items.len();
        self.items.push(Arc::new(Annotation {
            lookup: None,
            alias: alias.into(),
            function: None,
            kind: source.kind?,
            source: Some(source),
            distinct: false,
            snapshot: None,
            filter: None,
            nested: None,
            condition: false,
        }));
        Some(())
    }

    pub fn group_reference(&self, field: usize) -> bool {
        field >= ALIAS && self.group_references & (1 << (field - ALIAS)) != 0
    }

    pub fn mask(&mut self, schema: &Schema, fields: &[usize], was_model: bool) {
        if !fields.is_empty() {
            self.selected = 0;
            for &field in fields {
                if let Some(i) = field.checked_sub(ALIAS) {
                    self.selected |= 1 << i;
                }
            }
            self.group_references &= self.selected;
        }
        if was_model && self.groups.is_some() {
            self.model_groups(schema);
        }
    }

    fn model_groups(&mut self, schema: &Schema) {
        // Query.group_by=True isn't frozen until set_values() or exists().
        // Keep field order until compilation: HAVING can retain a non-PK
        // column even after exists() or values() removes it from SELECT.
        let mut groups: Vec<usize> = (0..schema.width()).collect();
        groups.extend(self.items.iter().enumerate().filter_map(|(i, a)| {
            (self.selected & (1 << i) != 0 && a.group_key()).then_some(ALIAS + i)
        }));
        self.groups = Some(groups);
        self.group_references = 0;
    }

    pub fn output<'a>(&'a self, schema: &'a Schema, select: &'a Select) -> Vec<Output<'a>> {
        if let Some(p) = &select.projection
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
        let loaded = select.loaded.as_deref();
        let base = (0..loaded.map_or_else(|| schema.width(), <[usize]>::len)).map(|index| {
            let field = loaded.map_or(index, |fields| fields[index]);
            Output {
                field,
                name: &schema.fields[field].attname,
                aliased: false,
            }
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
        select: &Select,
        py: Python<'py>,
    ) -> PyResult<(Bound<'py, PyTuple>, Bound<'py, PyTuple>)> {
        let columns = self.output(schema, select);
        let names = PyTuple::new(py, columns.iter().map(|c| c.name))?;
        let mut casts = Vec::new();
        for (index, column) in columns.iter().enumerate() {
            if let Some(item) = self.get(column.field)
                && let Some(convert) = item.converter(py)?
            {
                casts.push((index, convert));
            }
        }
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
            let Some(item) = Annotation::parse(schema, self, q_cls, input, filter) else {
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
                // Query.set_group_by() lists the columns before the annotations.
                groups.sort_by_key(|&field| if field < ALIAS { 0 } else { field });
                self.group_references = groups
                    .iter()
                    .filter_map(|field| field.checked_sub(ALIAS))
                    .fold(0, |mask, index| mask | 1 << index);
                self.groups = Some(groups);
            } else {
                self.model_groups(schema);
            }
        } else if projection.is_none() && self.groups.is_some() {
            self.model_groups(schema);
        }
        // Lookup groups by its inputs, and a subquery groups by its outer
        // columns. Other scalar annotations group by the result.
        if self.groups.is_some()
            && self
                .items
                .iter()
                .any(|item| item.lookup.is_some() || item.nested.is_some() || item.condition)
        {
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
                Some(Condition { filter, .. }) => Some(filter.replay(q_cls)?.0.get_item(0)?),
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

    pub fn expression(
        &self,
        schema: &Schema,
        q_cls: Option<&Bound<'_, PyType>>,
        tree: &Bound<'_, PyTuple>,
        allow_aggregates: bool,
    ) -> Option<Arc<Expression>> {
        let resolve = |name: &str| {
            if let Some(field) = schema.find(name) {
                return Expression::column(schema, field);
            }
            let reference = self.get(self.find(name)?)?;
            if reference.nested.is_some() {
                return None;
            }
            if allow_aggregates && reference.function.is_some() {
                let mut sql = String::new();
                reference.render_sql(&mut sql, true);
                return Some(Expression::aggregate(
                    sql,
                    reference.kind,
                    reference.source.as_deref(),
                    reference.filter.as_ref(),
                ));
            }
            if reference.function.is_some() || reference.lookup.is_some() || reference.condition {
                return None;
            }
            reference.source.clone()
        };
        Expression::parse(
            tree,
            &Context {
                schema,
                q_cls,
                functions: q_cls.is_some(),
                resolve: &resolve,
            },
        )
    }

    /// Read a comparison that Django uses as an expression of its own.
    pub fn lookup(
        &self,
        schema: &Schema,
        q_cls: &Bound<'_, PyType>,
        tree: &Bound<'_, PyTuple>,
    ) -> Option<(&'static str, Arc<Expression>)> {
        let (name, operator) = comparison_operator(string(&tree.get_item(0).ok()?)?)?;
        if tree.len() != 3 {
            return None;
        }
        let operand = |i| {
            let item = tree.get_item(i).ok()?;
            self.expression(schema, Some(q_cls), item.cast_exact().ok()?, false)
        };
        let expr = Expression::comparison(operand(1)?.as_ref(), operator, operand(2)?.as_ref())?;
        Some((name, expr))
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
            let (name, lookup) = split_lookup(key)?;
            (resolve(name)?, lookup)
        };
        let (lookup, operator) = comparison_operator(lookup)?;
        let (kind, target, mut having) = if let Some(item) = self.get(field) {
            let (kind, target) = item.lookup_target(schema)?;
            (kind, target, item.function.is_some())
        } else {
            // Scalar predicates on ordinary fields go through Filter::parse.
            if !matches!(input, Input::Expression(_)) {
                return None;
            }
            let attr = schema.fields.get(field)?;
            if attr.name != attr.attname || attr.kind == Kind::Other {
                return None;
            }
            (attr.kind, Some(field), false)
        };
        let value = match input {
            Input::Scalar(value) => {
                if value.is_none() || matches!(kind, Kind::Bool | Kind::Text) {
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
                let expr = self.expression(schema, None, tree, true)?;
                if expr.literal_only()
                    || expr.kind.is_none()
                    || (field >= ALIAS && kind == Kind::Bool)
                {
                    return None;
                }
                having |= expr.contains_aggregate();
                Right::Expression(expr, tree.clone().unbind())
            }
        };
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
