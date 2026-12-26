//! Resolve Django scalar expressions to trusted columns, operators and values.
//! Keep aliases expanded so the same expression can be used outside SELECT.

use super::annotations::Annotations;
use super::plan::{Kind, Schema};
use super::predicate::Filter;
use super::query::Subquery;
use super::scope;
use super::value::{Scalar, string};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyFloat, PyInt, PyString, PyTuple, PyType};
use std::sync::Arc;

mod functions;
mod windows;
pub(super) use functions::ListOptions;
pub(super) use windows::{Call, Window};

// Filtered aggregates may be embedded anywhere in an arithmetic expression.
// Keep bind order without converting PostgreSQL parameters until execution.
#[derive(Clone)]
pub(super) enum Parameter {
    Literal(Arc<Scalar>, Kind),
    Filter(Arc<Filter>, usize),
    Subquery(Arc<Py<Subquery>>, usize),
}

impl Eq for Parameter {}

impl PartialEq for Parameter {
    fn eq(&self, other: &Self) -> bool {
        match (self, other) {
            (Self::Literal(a, kind), Self::Literal(b, other)) => a == b && kind == other,
            (Self::Filter(a, i), Self::Filter(b, j)) => i == j && Arc::ptr_eq(a, b),
            (Self::Subquery(a, i), Self::Subquery(b, j)) => i == j && Arc::ptr_eq(a, b),
            _ => false,
        }
    }
}

pub(super) struct Expression {
    pub sql: String,
    // Django puts a single condition of CASE in parentheses when it resolves
    // the same expression again, for example for a filter or an ORDER BY.
    resolved: Option<String>,
    params: Vec<Parameter>,
    // None for a scalar. An aggregate expression groups by its non-aggregate
    // operands, which can themselves be expressions.
    groups: Option<Box<[Arc<Self>]>>,
    pub kind: Option<Kind>,
    pub field: Option<usize>,
    /// The model field that Django uses as the output field.
    pub output: Option<usize>,
    pub paths: u64,
    // Cap both depth and expansion. F("x") + F("x") can double at each step.
    pub nodes: usize,
    /// The conditions of each nested CASE. Their lookups need the same checks as a filter.
    pub filters: Vec<Arc<Filter>>,
    pub function: bool,
    /// The largest number of nested queries below a subquery in this expression.
    pub level: Option<usize>,
}

impl Eq for Expression {}

impl PartialEq for Expression {
    fn eq(&self, other: &Self) -> bool {
        self.sql == other.sql && self.params == other.params && self.groups == other.groups
    }
}

/// The names and the Q class that a tree can refer to.
pub(super) struct Context<'a, 'py> {
    pub schema: &'a Schema,
    /// None rejects CASE.
    pub q_cls: Option<&'a Bound<'py, PyType>>,
    /// Allow functions. An UPDATE supports only arithmetic.
    pub functions: bool,
    pub resolve: &'a dyn Fn(&str) -> Option<Arc<Expression>>,
    /// The annotations that a condition of CASE can name.
    pub annotations: Option<&'a Annotations>,
    /// Read an aggregate. None rejects it.
    pub aggregate: Option<&'a AggregateReader<'a, 'py>>,
}

pub(super) type AggregateReader<'a, 'py> =
    dyn Fn(&Bound<'py, PyTuple>) -> Option<Arc<Expression>> + 'a;

/// The parts of a rendered aggregate.
pub(super) struct Aggregate {
    pub sql: String,
    pub resolved: Option<String>,
    pub params: Vec<Parameter>,
    pub kind: Kind,
    pub output: Option<usize>,
    pub paths: u64,
    pub filters: Vec<Arc<Filter>>,
    pub function: bool,
    /// The size of the source.
    pub nodes: usize,
}

/// An expression that contains an aggregate groups by the keys of its operands.
fn groups<'a>(
    sources: impl Iterator<Item = &'a Arc<Expression>> + Clone,
) -> Option<Box<[Arc<Expression>]>> {
    sources
        .clone()
        .any(|source| source.contains_aggregate())
        .then(|| sources.flat_map(Expression::group_keys).cloned().collect())
}

fn numeric(kind: Kind) -> Option<Kind> {
    match kind {
        Kind::Float | Kind::Decimal => Some(kind),
        integer if integer.is_integer() => Some(Kind::Int4),
        _ => None,
    }
}

fn combined(lhs: Option<Kind>, op: &str, rhs: Option<Kind>) -> Option<Kind> {
    // Django keeps PositiveIntegerField bounds for these pairs except on subtraction.
    if op != "-" && lhs == Some(Kind::Positive4) && rhs == lhs {
        return lhs;
    }
    let left = numeric(lhs.or(rhs)?)?;
    let right = numeric(rhs.or(lhs)?)?;
    if left == right {
        return Some(left);
    }
    if op == "^" {
        return None;
    }
    match (left, right) {
        (Kind::Int4, other) | (other, Kind::Int4) => Some(other),
        _ => None,
    }
}

impl Expression {
    pub fn column(schema: &Schema, field: usize) -> Option<Arc<Self>> {
        let kind = schema.fields.get(field)?.kind;
        (kind != Kind::Other).then(|| {
            Arc::new(Self {
                sql: schema.columns[field].clone(),
                resolved: None,
                params: vec![],
                groups: None,
                kind: Some(kind),
                field: Some(field),
                output: Some(field),
                paths: schema.joins.as_ref().map_or(0, |j| j.path(field)),
                nodes: 1,
                filters: vec![],
                function: false,
                level: None,
            })
        })
    }

    fn literal(value: &Bound<'_, PyAny>, explicit: Option<Kind>) -> Option<Arc<Self>> {
        let read = |kind| {
            // FloatField converts the integer. The parameter is a float.
            let whole = explicit == Some(Kind::Float) && value.is_exact_instance_of::<PyInt>();
            Scalar::read(if whole { Kind::Int8 } else { kind }, value)
        };
        let (kind, sql, params) = if value.is_none() {
            (explicit, "NULL", vec![])
        } else {
            let kind = if let Some(kind) = explicit {
                kind
            } else if value.is_exact_instance_of::<PyInt>() {
                Kind::Int4
            } else if value.is_exact_instance_of::<PyFloat>() {
                Kind::Float
            } else if value.is_exact_instance_of::<PyBool>() {
                Kind::Bool
            } else if value.is_exact_instance_of::<PyString>() {
                Kind::Text
            } else {
                return None;
            };
            (
                Some(kind),
                "%s",
                vec![Parameter::Literal(Arc::new(read(kind)?), kind)],
            )
        };
        Some(Arc::new(Self {
            sql: sql.to_owned(),
            resolved: None,
            params,
            groups: None,
            kind,
            field: None,
            output: None,
            paths: 0,
            nodes: 1,
            filters: vec![],
            function: false,
            level: None,
        }))
    }

    pub fn comparison(lhs: &Self, operator: &'static str, rhs: &Self) -> Option<Arc<Self>> {
        // A lookup with an unresolved F() wraps numeric literals in Value().
        // Preserve those parameters even outside the other column's range.
        for input in [lhs, rhs] {
            if input.nodes != 1
                || !(input.kind?.is_integer()
                    || (input.field.is_none() && input.kind == Some(Kind::Float)))
            {
                return None;
            }
        }
        let sql = if rhs.field.is_some() {
            format!("{}{operator}({})", lhs.sql, rhs.sql)
        } else {
            format!("{}{operator}{}", lhs.sql, rhs.sql)
        };
        Some(Arc::new(Self {
            sql,
            resolved: None,
            params: lhs.params.iter().chain(&rhs.params).cloned().collect(),
            groups: None,
            kind: Some(Kind::Bool),
            field: None,
            output: None,
            paths: lhs.paths | rhs.paths,
            nodes: 3,
            filters: vec![],
            function: false,
            level: None,
        }))
    }

    pub fn aggregate(parts: Aggregate) -> Arc<Self> {
        Arc::new(Self {
            sql: parts.sql,
            resolved: parts.resolved,
            params: parts.params,
            kind: Some(parts.kind),
            field: None,
            output: parts.output,
            paths: parts.paths,
            nodes: parts.nodes + 1,
            filters: parts.filters,
            function: parts.function,
            groups: Some(Box::default()),
            level: None,
        })
    }

    /// Django puts an aggregate that has a default in Coalesce.
    pub fn with_default(self: Arc<Self>, (value, kind): (Scalar, Kind)) -> Arc<Self> {
        let wrap = |sql: &str| format!("COALESCE({sql}, %s)");
        let mut params = self.params.clone();
        params.push(Parameter::Literal(Arc::new(value), kind));
        Self::aggregate(Aggregate {
            sql: wrap(&self.sql),
            resolved: self.resolved.as_deref().map(wrap),
            params,
            kind,
            output: self.output,
            paths: self.paths,
            filters: self.filters.clone(),
            function: true,
            nodes: self.nodes,
        })
    }

    /// A column of an outer query or of a subquery. It is not a column of this schema.
    pub fn outer(sql: String, kind: Kind) -> Arc<Self> {
        Arc::new(Self {
            sql,
            params: vec![],
            groups: None,
            kind: Some(kind),
            field: None,
            output: None,
            paths: 0,
            nodes: 2,
            filters: vec![],
            function: false,
            resolved: None,
            level: None,
        })
    }

    /// The one value of a subquery.
    pub fn subquery(operand: &Bound<'_, Subquery>, schema: &Schema) -> Option<Arc<Self>> {
        let inner = operand.get();
        let source = Arc::new(operand.clone().unbind());
        let params = 0..inner.parameters();
        Some(Arc::new(Self {
            sql: inner.expression(schema)?,
            params: params
                .map(|index| Parameter::Subquery(source.clone(), index))
                .collect(),
            groups: None,
            kind: Some(inner.kind()?),
            field: None,
            output: None,
            paths: scope::paths(&inner.statement.sql, schema)?,
            nodes: 2,
            filters: vec![],
            function: false,
            resolved: None,
            level: Some(inner.level),
        }))
    }

    pub fn params(&self) -> &[Parameter] {
        &self.params
    }

    pub fn literal_only(&self) -> bool {
        self.nodes == 1 && self.field.is_none()
    }

    pub fn contains_aggregate(&self) -> bool {
        self.groups.is_some()
    }

    pub fn group_keys(self: &Arc<Self>) -> &[Arc<Self>] {
        if self.literal_only() {
            &[]
        } else {
            self.groups
                .as_deref()
                .unwrap_or_else(|| std::slice::from_ref(self))
        }
    }

    pub fn wrap_rhs(&self) -> bool {
        scope::is_bare(&self.sql) || !self.literal_only() && !self.sql.starts_with('(')
    }

    /// The SQL after Django resolves this expression again.
    pub fn resolved_sql(&self) -> &str {
        self.resolved.as_deref().unwrap_or(&self.sql)
    }

    pub fn changes_when_resolved(&self) -> bool {
        self.resolved.is_some()
    }

    pub fn parse<'py>(item: &Bound<'py, PyTuple>, context: &Context<'_, 'py>) -> Option<Arc<Self>> {
        Self::node(item, context, 0)
    }

    fn node<'py>(
        item: &Bound<'py, PyTuple>,
        context: &Context<'_, 'py>,
        depth: usize,
    ) -> Option<Arc<Self>> {
        if depth > 12 || !item.is_exact_instance_of::<PyTuple>() {
            return None;
        }
        let tag = item.get_item(0).ok()?;
        match (string(&tag)?, item.len()) {
            ("F", 2) => (context.resolve)(string(&item.get_item(1).ok()?)?),
            ("V", 2) => Self::literal(&item.get_item(1).ok()?, None),
            ("V", 4) if context.functions => {
                let kind = Kind::parse(string(&item.get_item(2).ok()?)?)?;
                Self::literal(&item.get_item(1).ok()?, Some(kind))
            }
            ("O", 4) => scope::reference(item),
            ("S", 2) if depth > 0 => {
                Self::subquery(item.get_item(1).ok()?.cast_exact().ok()?, context.schema)
            }
            ("AGG", 7) => (context.aggregate?)(item),
            ("CASE", 5) if context.functions => Self::case(item, context, depth),
            (name, 4) if context.functions => Self::call(name, item, context, depth),
            (op @ ("+" | "-" | "*" | "/" | "%%" | "^"), 3) => {
                let child = |i| {
                    Self::node(
                        item.get_item(i).ok()?.cast_exact::<PyTuple>().ok()?,
                        context,
                        depth + 1,
                    )
                };
                let lhs = child(1)?;
                let rhs = child(2)?;
                let nodes = lhs.nodes + rhs.nodes + 1;
                if nodes > 256 {
                    return None;
                }
                let kind = combined(lhs.kind, op, rhs.kind)?;
                Some(Arc::new(Self {
                    sql: format!("({} {op} {})", lhs.sql, rhs.sql),
                    resolved: (lhs.resolved.is_some() || rhs.resolved.is_some())
                        .then(|| format!("({} {op} {})", lhs.resolved_sql(), rhs.resolved_sql())),
                    groups: groups([&lhs, &rhs].into_iter()),
                    params: lhs.params.iter().chain(&rhs.params).cloned().collect(),
                    kind: Some(kind),
                    field: None,
                    output: None,
                    paths: lhs.paths | rhs.paths,
                    nodes,
                    filters: lhs.filters.iter().chain(&rhs.filters).cloned().collect(),
                    function: lhs.function || rhs.function,
                    level: lhs.level.max(rhs.level),
                }))
            }
            _ => None,
        }
    }

    pub fn parameters(&self) -> usize {
        self.params.len()
    }

    pub fn parameter<'py>(
        &self,
        index: usize,
        integers: &Bound<'py, PyTuple>,
    ) -> PyResult<Bound<'py, PyAny>> {
        match &self.params[index] {
            // Django Value(int) uses IntegerField, regardless of the LHS.
            Parameter::Literal(value, kind) => value.bind(*kind, integers),
            Parameter::Filter(filter, index) => filter.bind(*index, integers),
            Parameter::Subquery(inner, index) => {
                inner.bind(integers.py()).get().bind(*index, integers)
            }
        }
    }

    pub fn bind<'py>(
        &self,
        integers: &Bound<'py, PyTuple>,
        binds: &mut Vec<Bound<'py, PyAny>>,
    ) -> PyResult<()> {
        for index in 0..self.params.len() {
            binds.push(self.parameter(index, integers)?);
        }
        Ok(())
    }
}

pub(super) type SqlParams<'py> = (String, Vec<Bound<'py, PyAny>>);

/// Scalar in an UPDATE. No aliases or expressions referring to other tables.
pub(super) fn scalar<'py>(
    schema: &Schema,
    expression: &Bound<'py, PyTuple>,
    integers: &Bound<'py, PyTuple>,
) -> PyResult<Option<SqlParams<'py>>> {
    let context = Context {
        schema,
        q_cls: None,
        functions: false,
        resolve: &|name| Expression::column(schema, schema.find(name)?),
        annotations: None,
        aggregate: None,
    };
    let Some(expr) = Expression::parse(expression, &context) else {
        return Ok(None);
    };
    let mut params = vec![];
    expr.bind(integers, &mut params)?;
    Ok(Some((expr.sql.clone(), params)))
}

#[cfg(test)]
mod tests {
    use super::super::plan::Field;
    use super::*;

    fn schema() -> Schema {
        Schema::new(
            "invoice".into(),
            vec![Field {
                name: "id".into(),
                attname: "id".into(),
                column: "key with spaces".into(),
                kind: Kind::Auto,
                nullable: false,
            }],
            0,
            vec![],
            (6, 1),
        )
        .unwrap()
    }

    #[test]
    fn expression_operators_and_column_names_are_resolved() -> PyResult<()> {
        Python::initialize();
        Python::attach(|py| {
            let schema = schema();
            let adapters = py
                .eval(c"(int,int,int)", None, None)?
                .cast_into::<PyTuple>()?;
            let input = py
                .eval(c"('-', ('V', 7), ('+', ('F', 'pk'), ('V', 1)))", None, None)?
                .cast_into::<PyTuple>()?;
            let (sql, params) = scalar(&schema, &input, &adapters)?.unwrap();
            assert_eq!(sql, r#"(%s - ("invoice"."key with spaces" + %s))"#);
            assert_eq!(params[0].extract::<i32>()?, 7);
            assert_eq!(params[1].extract::<i32>()?, 1);

            for input in [
                c"('+; SELECT 1', ('F','id'), ('V', 1))",
                c"('F', 'id + 1')",
                c"('+', ('F','id'), ('V', 2**64))",
                c"('+', ('F','id'), ('V', '1'))",
            ] {
                let input = py.eval(input, None, None)?.cast_into::<PyTuple>()?;
                assert!(scalar(&schema, &input, &adapters)?.is_none());
            }
            Ok(())
        })
    }
}
